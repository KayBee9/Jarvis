"""Two-way sync with one Google calendar, run only when the user asks.
Google's changes are applied first, so Google wins if both sides changed an event."""
import asyncio
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import asyncpg
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from app import calendar_events as store
from app.config import get_settings

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
_lock = asyncio.Lock()


class NotConfigured(Exception):
    pass


def _service():
    settings = get_settings()
    needed = (settings.google_client_id, settings.google_client_secret,
              settings.google_refresh_token, settings.google_calendar_id)
    if not all(needed) or settings.google_calendar_id == "primary":
        raise NotConfigured
    credentials = Credentials(
        token=None,
        refresh_token=settings.google_refresh_token,
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=SCOPES,
    )
    return build("calendar", "v3", credentials=credentials, cache_discovery=False)


async def _run(request) -> dict:
    """The Google client blocks, so keep it off the event loop."""
    return await asyncio.to_thread(request.execute)


async def _get_token_db(conn: asyncpg.Connection, calendar_id: str) -> str | None:
    return await conn.fetchval("select sync_token from calendar_sync where calendar_id = $1", calendar_id)


async def _set_token_db(conn: asyncpg.Connection, calendar_id: str, token: str) -> None:
    await conn.execute(
        "insert into calendar_sync (calendar_id, sync_token) values ($1, $2) "
        "on conflict (calendar_id) do update set sync_token = excluded.sync_token",
        calendar_id, token,
    )


def _moment(value: dict) -> datetime:
    if "date" in value:
        return store.utc_midnight(date.fromisoformat(value["date"]))
    return datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))


def _time_body(event: dict, moment: datetime) -> dict:
    # The unused key is sent as null so an event can switch between timed and all-day.
    if event["all_day"]:
        return {"date": moment.astimezone(timezone.utc).date().isoformat(), "dateTime": None}
    local = moment.astimezone(ZoneInfo(event["timezone"]))
    return {"dateTime": local.isoformat(), "timeZone": event["timezone"], "date": None}


def _body(event: dict) -> dict:
    body = {
        "summary": event["title"],
        "location": event["location"] or "",
        "start": _time_body(event, event["starts_at"]),
        "end": _time_body(event, event["ends_at"]),
        "status": "confirmed",
    }
    if not event["series_id"]:
        body["recurrence"] = list(event["recurrence"])
    return body


async def _changes(service, calendar_id: str, token: str | None) -> tuple[list[dict], str]:
    items, page = [], None
    while True:
        options = {"calendarId": calendar_id, "showDeleted": True, "singleEvents": False,
                   "maxResults": 2500, "pageToken": page}
        if token:
            options["syncToken"] = token
        response = await _run(service.events().list(**options))
        items += response.get("items", [])
        page = response.get("nextPageToken")
        if not page:
            return items, response["nextSyncToken"]


async def _apply(conn, calendar_id: str, item: dict, rows: list[dict], timezone_name: str) -> bool:
    """Copy one Google change into the database. Returns whether anything changed."""
    series = None
    if item.get("recurringEventId"):
        series = next((r for r in rows if r["google_id"] == item["recurringEventId"]), None)
        if series is None:
            return False
    original = _moment(item["originalStartTime"]) if series else None
    local = next(
        (r for r in rows
         if r["google_id"] == item["id"] or r["id"].hex == item["id"]
         or (series and r["series_id"] == series["id"] and r["original_start"] == original)),
        None,
    )
    # Unchanged since we last saw it, e.g. our own edit coming back.
    if local and local["google_etag"] and local["google_etag"] == item.get("etag"):
        return False

    cancelled = item.get("status") == "cancelled"
    if cancelled and not series:
        if not local:
            return False
        if local["dirty"]:
            print(f"[calendar] Google deleted it; dropping local version: {local}")
        await store.delete_event_db(conn, local["id"])
        rows[:] = [r for r in rows if local["id"] not in (r["id"], r["series_id"])]
        return True

    if local and local["dirty"]:
        print(f"[calendar] Google wins; overwritten local version: {local}")
    event = dict(local) if local else store.new_event("", None, None, timezone_name)
    event.update(calendar_id=calendar_id, google_id=item["id"], google_etag=item.get("etag"),
                 dirty=False, deleted=False, cancelled=cancelled)
    if series:
        event.update(series_id=series["id"], original_start=original)
    if cancelled:
        # A removed occurrence carries no details, so borrow the series'.
        event.update(title=series["title"], starts_at=original, ends_at=original,
                     all_day=series["all_day"], timezone=series["timezone"])
    else:
        event.update(
            title=item.get("summary") or "(no title)",
            location=item.get("location") or None,
            starts_at=_moment(item["start"]),
            ends_at=_moment(item["end"]),
            all_day="date" in item["start"],
            timezone=item["start"].get("timeZone") or (series or event)["timezone"],
            recurrence=item.get("recurrence", []),
        )
    await store.save_event_db(conn, event)
    rows[:] = [r for r in rows if r["id"] != event["id"]] + [event]
    return True


async def _send(service, calendar_id: str, event: dict, series: dict | None) -> dict | None:
    """Send one local change. Returns Google's copy, or None after a deletion."""
    api = service.events()
    if series:
        key = event["original_start"].astimezone(timezone.utc)
        found = await _run(api.instances(
            calendarId=calendar_id, eventId=series["google_id"], showDeleted=True,
            originalStart=key.date().isoformat() if event["all_day"] else key.isoformat(),
        ))
        instance = found["items"][0]["id"]
        if event["cancelled"]:
            await _run(api.delete(calendarId=calendar_id, eventId=instance))
            return {"id": instance}
        return await _run(api.patch(calendarId=calendar_id, eventId=instance, body=_body(event)))
    if event["deleted"]:
        try:
            await _run(api.delete(calendarId=calendar_id, eventId=event["google_id"]))
        except HttpError as error:
            if error.resp.status not in (404, 410):
                raise
        return None
    if not event["google_id"]:
        # Our own ID makes a retried insert harmless.
        body = {**_body(event), "id": event["id"].hex}
        body["start"] = {k: v for k, v in body["start"].items() if v is not None}
        body["end"] = {k: v for k, v in body["end"].items() if v is not None}
        try:
            return await _run(api.insert(calendarId=calendar_id, body=body))
        except HttpError as error:
            if error.resp.status != 409:
                raise
    request = api.patch(calendarId=calendar_id, eventId=event["google_id"] or event["id"].hex,
                        body=_body(event))
    if event["google_etag"]:
        # Don't overwrite an edit made in Google since we read it.
        request.headers["If-Match"] = event["google_etag"]
    return await _run(request)


async def sync(conn: asyncpg.Connection, timezone_name: str) -> dict[str, int]:
    """Fetch Google's changes, then send ours. Returns counts for the reply."""
    async with _lock:
        service = _service()
        calendar_id = get_settings().google_calendar_id
        token = await _get_token_db(conn, calendar_id)
        try:
            items, next_token = await _changes(service, calendar_id, token)
        except HttpError as error:
            if error.resp.status != 410:
                raise
            # Token expired: read everything again. Nothing is deleted just for being absent.
            items, next_token = await _changes(service, calendar_id, None)

        rows = await store.list_events_db(conn)
        result = {"received": 0, "sent": 0, "failed": 0}
        # Series before their exceptions.
        for item in sorted(items, key=lambda i: bool(i.get("recurringEventId"))):
            result["received"] += await _apply(conn, calendar_id, item, rows, timezone_name)
        await _set_token_db(conn, calendar_id, next_token)

        by_id = {r["id"]: r for r in rows}
        pending = [r for r in rows if r["dirty"] and r["calendar_id"] in (None, calendar_id)]
        for event in sorted(pending, key=lambda r: bool(r["series_id"])):
            series = by_id.get(event["series_id"])
            if series and (series["deleted"] or not series["google_id"]):
                continue
            try:
                remote = await _send(service, calendar_id, event, series)
            except (HttpError, IndexError) as error:
                print(f"[calendar] could not send {event['title']!r}: {error}")
                result["failed"] += 1
                continue
            if remote is None:
                await store.delete_event_db(conn, event["id"])
            else:
                event.update(calendar_id=calendar_id, google_id=remote["id"],
                             google_etag=remote.get("etag"), dirty=False)
                await store.save_event_db(conn, event)
            result["sent"] += 1
        return result
