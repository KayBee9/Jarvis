"""Reminders tied to calendar events. They are ordinary reminders, plus a link row that
lets them follow the event when it moves, is cancelled, or comes round again."""
from datetime import datetime, time, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg

from app import calendar_events as store, reminders

_FIELDS = (
    "reminder_id", "event_id", "offset_seconds", "every_occurrence", "occurrence",
    "synced_due", "synced_title", "suspended",
)


class Passed(Exception):
    """The reminder would already be in the past."""


async def list_links_db(conn: asyncpg.Connection) -> list[dict]:
    rows = await conn.fetch(f"select {', '.join(_FIELDS)} from event_reminders")
    return [dict(row) for row in rows]


async def save_link_db(conn: asyncpg.Connection, link: dict) -> None:
    placeholders = ", ".join(f"${i}" for i in range(1, len(_FIELDS) + 1))
    updates = ", ".join(f"{name} = excluded.{name}" for name in _FIELDS[1:])
    await conn.execute(
        f"insert into event_reminders ({', '.join(_FIELDS)}) values ({placeholders}) "
        f"on conflict (reminder_id) do update set {updates}",
        *(link[name] for name in _FIELDS),
    )


def _found(rows: list[dict], event_id: UUID, now: datetime) -> list[dict]:
    """The event's occurrences, far enough either way to include yearly ones."""
    return [
        o for o in store.occurrences(rows, now - timedelta(days=400), now + timedelta(days=800))
        if (o["event"]["series_id"] or o["event"]["id"]) == event_id
    ]


def _repeats(rows: list[dict], event_id: UUID) -> bool:
    return any(r["id"] == event_id and r["recurrence"] for r in rows)


def due_time(occurrence: dict, offset_seconds: int) -> datetime:
    start = occurrence["start"]
    if occurrence["event"]["all_day"]:
        start = datetime.combine(start.date(), time(9), start.tzinfo)  # not midnight
    return start - timedelta(seconds=offset_seconds)


def find_link(links: list[dict], event_id: UUID, original: datetime, repeats: bool) -> dict | None:
    """The reminder that covers one occurrence, preferring one set just for it."""
    own = [l for l in links if l["event_id"] == event_id and not l["suspended"]]
    if not repeats:
        return own[0] if own else None
    single = [l for l in own if not l["every_occurrence"] and l["occurrence"] == original]
    every = [l for l in own if l["every_occurrence"]]
    return (single or every or [None])[0]


async def remove(conn, event_id: UUID, original: datetime, every: bool, repeats: bool) -> None:
    for link in await list_links_db(conn):
        if link["event_id"] != event_id:
            continue
        if not repeats or (link["every_occurrence"] if every else
                           not link["every_occurrence"] and link["occurrence"] == original):
            await reminders.delete_reminder_db(conn, link["reminder_id"])


async def add(
    conn, rows: list[dict], event_id: UUID, original: datetime, offset_seconds: int,
    every: bool, timezone_name: str, now: datetime,
) -> tuple[dict, datetime]:
    """Create (or replace) the reminder for one occurrence, or for every one."""
    repeats = _repeats(rows, event_id)
    every = every and repeats
    found = _found(rows, event_id, now.astimezone(ZoneInfo(timezone_name)))
    if every:
        found = [o for o in found if due_time(o, offset_seconds) > now]
    elif repeats:
        found = [o for o in found if o["original"] == original]
    if not found or due_time(found[0], offset_seconds) <= now:
        raise Passed
    occurrence = found[0]
    due = due_time(occurrence, offset_seconds)
    title = occurrence["event"]["title"]
    await remove(conn, event_id, original, every, repeats)
    reminder = await reminders.create_reminder_db(conn, title, due, None, timezone_name)
    await save_link_db(conn, dict(
        reminder_id=reminder["id"], event_id=event_id, offset_seconds=offset_seconds,
        every_occurrence=every, occurrence=occurrence["original"], synced_due=due,
        synced_title=title, suspended=False,
    ))
    return reminder, due


def _pick(found: list[dict], link: dict, repeats: bool, now: datetime) -> dict | None:
    """The occurrence a link should point at now."""
    if not repeats:
        return found[0] if found else None
    wanted = link["occurrence"]
    for same in (lambda o: o["original"] == wanted,
                 # The series moved to another time on the same day.
                 lambda o: o["original"].astimezone(timezone.utc).date() == wanted.astimezone(timezone.utc).date()):
        match = next((o for o in found if same(o)), None)
        if match:
            return match
    if link["every_occurrence"]:
        return next((o for o in found
                     if o["original"] > wanted and due_time(o, link["offset_seconds"]) > now), None)
    return None


async def refresh(conn, now: datetime | None = None) -> None:
    """Bring linked reminders up to date after the calendar changed."""
    links = await list_links_db(conn)
    if not links:
        return
    now = now or datetime.now(timezone.utc)
    rows = await store.list_events_db(conn)
    for link in links:
        reminder = await reminders.get_reminder_db(conn, link["reminder_id"])
        # Cancelled by the user: leave it that way.
        if not reminder or (reminder["completed_at"] and not link["suspended"]):
            continue
        tz = ZoneInfo(reminder["timezone"])
        event_id = link["event_id"]
        occurrence = _pick(_found(rows, event_id, now.astimezone(tz)), link, _repeats(rows, event_id), now)
        if occurrence is None:
            if not link["suspended"]:
                await reminders.update_reminder_db(conn, {**reminder, "completed_at": now})
                await save_link_db(conn, {**link, "suspended": True})
            continue
        due = due_time(occurrence, link["offset_seconds"])
        title = occurrence["event"]["title"]
        changes = {}
        if link["suspended"]:
            changes["completed_at"] = None
        # Only what the event itself changed, so edits made to the reminder survive.
        if link["suspended"] or due != link["synced_due"]:
            changes.update(due_at=due, anchor_at=due, snoozed_until=None)
        if title != link["synced_title"]:
            changes["content"] = title
        if changes:
            await reminders.update_reminder_db(conn, {**reminder, **changes})
            await save_link_db(conn, {
                **link, "occurrence": occurrence["original"], "synced_due": due,
                "synced_title": title, "suspended": False,
            })


async def refresh_safely(conn, now: datetime | None = None) -> None:
    """A failure here must not hide that the calendar change itself was saved."""
    try:
        await refresh(conn, now)
    except asyncpg.PostgresError as error:
        print(f"[calendar] could not update event reminders: {error}")


async def advance(conn, reminder: dict) -> bool:
    """On Done: move an every-occurrence reminder to the next one. False if it isn't one."""
    try:
        links = await list_links_db(conn)
    except asyncpg.PostgresError as error:
        print(f"[calendar] could not read event reminders: {error}")
        return False
    link = next((l for l in links if l["reminder_id"] == reminder["id"] and l["every_occurrence"]), None)
    if not link:
        return False
    rows = await store.list_events_db(conn)
    now = datetime.now(timezone.utc)
    later = [
        o for o in _found(rows, link["event_id"], now.astimezone(ZoneInfo(reminder["timezone"])))
        if o["original"] > link["occurrence"] and due_time(o, link["offset_seconds"]) > now
    ]
    if not later:
        return False
    due = due_time(later[0], link["offset_seconds"])
    await reminders.update_reminder_db(
        conn, {**reminder, "due_at": due, "anchor_at": due, "snoozed_until": None}
    )
    await save_link_db(conn, {**link, "occurrence": later[0]["original"], "synced_due": due})
    return True
