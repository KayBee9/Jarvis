"""Endpoints behind the calendar panel."""
from datetime import datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo, available_timezones

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime

from app import calendar_events as store, event_reminders
from app.db import get_db
from app.models import CalendarEventRequest, CalendarEventUpdateRequest

router = APIRouter(prefix="/api/calendar")

_RULES = {
    "daily": "FREQ=DAILY", "weekdays": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", "weekly": "FREQ=WEEKLY",
    "monthly": "FREQ=MONTHLY", "yearly": "FREQ=YEARLY",
}


def _repeat_name(recurrence: list[str]) -> str:
    """One of the panel's choices, "" for none, or "custom" for anything it can't express."""
    if not recurrence:
        return ""
    rule = recurrence[0].removeprefix("RRULE:")
    for name, known in _RULES.items():
        if rule == known or (name == "weekly" and rule in {f"FREQ=WEEKLY;BYDAY={d}" for d in store.DAY_CODES}):
            return name
    return "custom"


def _zone(name: str) -> ZoneInfo:
    if name not in available_timezones():
        raise HTTPException(status_code=422, detail="Unknown timezone")
    return ZoneInfo(name)


def _require(conn) -> None:
    if not conn:
        raise HTTPException(status_code=503, detail="DATABASE_URL is not configured")


def _times(payload: CalendarEventRequest) -> tuple[datetime, datetime]:
    if payload.all_day:
        first, last = payload.start_date, payload.end_date or payload.start_date
        if not first or last < first:
            raise HTTPException(status_code=422, detail="Check the dates")
        return store.utc_midnight(first), store.utc_midnight(last + timedelta(days=1))
    if not payload.start or not payload.end or payload.end <= payload.start:
        raise HTTPException(status_code=422, detail="The event must end after it starts")
    return payload.start, payload.end


def _find(rows: list[dict], event_id: UUID, original: datetime, tz: ZoneInfo) -> dict:
    around = original.astimezone(tz)
    for occurrence in store.occurrences(rows, around - timedelta(days=400), around + timedelta(days=400)):
        if occurrence["event"]["id"] == event_id and occurrence["original"] == original:
            return occurrence
    raise HTTPException(status_code=404, detail="Event not found")


def _check_reminder(payload: CalendarEventRequest, starts_at: datetime, repeats: bool, tz: ZoneInfo) -> None:
    """Reject a reminder that is already over before anything is saved."""
    wanted = payload.reminder
    if not wanted or wanted.seconds is None or (wanted.every and repeats):
        return
    shown = {"start": starts_at.astimezone(tz), "event": {"all_day": payload.all_day}}
    if payload.all_day:
        shown["start"] = datetime.combine(starts_at.date(), datetime.min.time(), tz)
    if event_reminders.due_time(shown, wanted.seconds) <= datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail="The reminder time has already passed")


async def _set_reminder(conn, payload, event_id: UUID, original: datetime, repeats: bool) -> None:
    wanted = payload.reminder
    if not wanted:
        return
    if wanted.seconds is None:
        await event_reminders.remove(conn, event_id, original, wanted.every, repeats)
        return
    try:
        await event_reminders.add(
            conn, await store.list_events_db(conn), event_id, original, wanted.seconds,
            wanted.every, payload.timezone, datetime.now(timezone.utc),
        )
    except event_reminders.Passed:
        raise HTTPException(status_code=422, detail="Saved, but the reminder time has already passed")


@router.get("/occurrences")
async def list_occurrences(
    start: AwareDatetime, end: AwareDatetime, timezone_name: str,
    conn: asyncpg.Connection | None = Depends(get_db),
) -> list[dict]:
    _require(conn)
    tz = _zone(timezone_name)
    if not timedelta(0) < end - start <= timedelta(days=100):
        raise HTTPException(status_code=422, detail="Ask for up to 100 days")
    rows = await store.list_events_db(conn)
    links = await event_reminders.list_links_db(conn)
    recurrences = {r["id"]: r["recurrence"] for r in rows}
    result = []
    for occurrence in store.occurrences(rows, start.astimezone(tz), end.astimezone(tz)):
        event = occurrence["event"]
        master_id = event["series_id"] or event["id"]
        recurrence = recurrences.get(master_id) or []
        link = event_reminders.find_link(links, master_id, occurrence["original"], bool(recurrence))
        item = {
            "id": event["id"], "title": event["title"], "location": event["location"],
            "all_day": event["all_day"], "original": occurrence["original"],
            "repeats": bool(recurrence), "repeat": _repeat_name(recurrence),
            "reminder": link and {"seconds": link["offset_seconds"], "every": link["every_occurrence"]},
        }
        if event["all_day"]:
            item.update(start_date=occurrence["start"].date(),
                        end_date=(occurrence["end"] - timedelta(days=1)).date())
        else:
            item.update(start=occurrence["start"], end=occurrence["end"])
        result.append(item)
    return result


@router.post("/events")
async def create_event(
    payload: CalendarEventRequest, conn: asyncpg.Connection | None = Depends(get_db),
) -> dict[str, str]:
    _require(conn)
    tz = _zone(payload.timezone)
    starts_at, ends_at = _times(payload)
    rule = _RULES.get(payload.repeat or "")
    _check_reminder(payload, starts_at, bool(rule), tz)
    event = store.new_event(
        " ".join(payload.title.split()), starts_at, ends_at, payload.timezone,
        location=(payload.location or "").strip() or None, all_day=payload.all_day,
        recurrence=[f"RRULE:{rule}"] if rule else [],
    )
    if rule:
        actual = store.first_start(event)
        event.update(starts_at=actual, ends_at=actual + (ends_at - starts_at))
    await store.save_event_db(conn, event)
    await _set_reminder(conn, payload, event["id"], event["starts_at"], bool(rule))
    return {"detail": "Event added"}


@router.put("/events/{event_id}")
async def update_event(
    event_id: UUID, payload: CalendarEventUpdateRequest,
    conn: asyncpg.Connection | None = Depends(get_db),
) -> dict[str, str]:
    _require(conn)
    tz = _zone(payload.timezone)
    starts_at, ends_at = _times(payload)
    rows = await store.list_events_db(conn)
    occurrence = _find(rows, event_id, payload.original, tz)
    event = occurrence["event"]
    master_id = event["series_id"] or event["id"]
    current = next((r["recurrence"] for r in rows if r["id"] == master_id), [])
    series = bool(current) and payload.scope == "series"

    # A repeat change applies to a whole series, or turns a single event into one.
    recurrence = None
    if payload.repeat is not None and payload.repeat != _repeat_name(current) and (series or not current):
        rule = _RULES.get(payload.repeat)
        recurrence = [f"RRULE:{rule}"] if rule else []
    repeats = bool(current) if recurrence is None else bool(recurrence)

    if payload.all_day:
        was = (occurrence["start"].date(), (occurrence["end"] - timedelta(days=1)).date())
        retime = not event["all_day"] or was != (payload.start_date, payload.end_date or payload.start_date)
    else:
        retime = event["all_day"] or (occurrence["start"], occurrence["end"]) != (starts_at, ends_at)
    details = {"title": " ".join(payload.title.split()), "location": (payload.location or "").strip() or None}
    details = {name: value for name, value in details.items() if value != event[name]}

    _check_reminder(payload, starts_at, repeats, tz)
    original = occurrence["original"]
    saved_id = master_id
    if retime or details or recurrence is not None:
        try:
            changed, _ = await store.change(
                conn, rows, occurrence, series, starts_at, ends_at, payload.all_day,
                retime=retime, recurrence=recurrence, **details,
            )
        except store.FixedDay:
            raise HTTPException(status_code=422, detail="This series' day can only be moved in Google Calendar")
        saved_id = changed["series_id"] or changed["id"]
        # The occurrence has a new key if the event or series itself moved.
        if not changed["series_id"] and (retime or recurrence is not None):
            original = starts_at if repeats else changed["starts_at"]
    await event_reminders.refresh_safely(conn)
    await _set_reminder(conn, payload, saved_id, original, repeats)
    return {"detail": "Event updated"}


@router.delete("/events/{event_id}")
async def delete_event(
    event_id: UUID, original: AwareDatetime, scope: str = "one",
    conn: asyncpg.Connection | None = Depends(get_db),
) -> dict[str, str]:
    _require(conn)
    rows = await store.list_events_db(conn)
    occurrence = _find(rows, event_id, original, ZoneInfo("UTC"))
    event = occurrence["event"]
    master = next((r for r in rows if r["id"] == event["series_id"]), event)
    await store.cancel(conn, rows, occurrence, bool(master["recurrence"]) and scope == "series")
    await event_reminders.refresh_safely(conn)
    return {"detail": "Event deleted"}
