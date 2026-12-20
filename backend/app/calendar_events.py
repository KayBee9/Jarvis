"""Calendar event storage, repeating events (RRULE), and moving or cancelling them."""
import re
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import asyncpg
from dateutil.rrule import rrulestr

_FIELDS = (
    "id", "title", "location", "starts_at", "ends_at", "all_day", "timezone", "recurrence",
    "series_id", "original_start", "cancelled", "calendar_id", "google_id", "google_etag",
    "dirty", "deleted",
)
_COLUMNS = ", ".join(_FIELDS)
DAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def new_event(title: str, starts_at: datetime, ends_at: datetime, timezone_name: str, **extra) -> dict:
    event = dict.fromkeys(_FIELDS)
    event.update(
        id=uuid4(), title=title, starts_at=starts_at, ends_at=ends_at, timezone=timezone_name,
        all_day=False, recurrence=[], cancelled=False, dirty=True, deleted=False,
    )
    event.update(extra)
    return event


async def list_events_db(conn: asyncpg.Connection) -> list[dict]:
    """Every row, including exceptions and pending deletions. Fine for one person's calendar."""
    rows = await conn.fetch(f"select {_COLUMNS} from calendar_events order by starts_at")
    return [dict(row) for row in rows]


async def save_event_db(conn: asyncpg.Connection, event: dict) -> None:
    """Insert or overwrite one row."""
    placeholders = ", ".join(f"${i}" for i in range(1, len(_FIELDS) + 1))
    updates = ", ".join(f"{name} = excluded.{name}" for name in _FIELDS[1:])
    await conn.execute(
        f"insert into calendar_events ({_COLUMNS}) values ({placeholders}) "
        f"on conflict (id) do update set {updates}",
        *(event[name] for name in _FIELDS),
    )


async def delete_event_db(conn: asyncpg.Connection, event_id: UUID) -> None:
    """Remove a row for good. Its exceptions go with it."""
    await conn.execute("delete from calendar_events where id = $1", event_id)


async def remove_event(conn: asyncpg.Connection, event: dict) -> None:
    """Delete on the user's behalf: keep a marker if Google still has to be told."""
    if event["google_id"]:
        await save_event_db(conn, {**event, "deleted": True, "dirty": True})
    else:
        await delete_event_db(conn, event["id"])


def utc_midnight(day: date) -> datetime:
    return datetime.combine(day, time(), timezone.utc)


def _rule(event: dict):
    """The series' rule in wall-clock time, so 9:00 stays 9:00 across daylight saving."""
    lines = [line for line in event["recurrence"] if line.startswith("RRULE")]
    if not lines:
        return None
    if event["all_day"]:
        start = event["starts_at"].astimezone(timezone.utc).replace(tzinfo=None)
    else:
        start = event["starts_at"].astimezone(ZoneInfo(event["timezone"]))
    return rrulestr(lines[0], dtstart=start)


def _excluded(event: dict) -> set[datetime]:
    """Moments removed by EXDATE lines."""
    found = set()
    for line in event["recurrence"]:
        if not line.startswith("EXDATE"):
            continue
        head, values = line.split(":", 1)
        zone = head.partition("TZID=")[2].split(";")[0]
        for value in values.split(","):
            moment = datetime.strptime(value[:15], "%Y%m%dT%H%M%S" if "T" in value else "%Y%m%d")
            tz = timezone.utc if value.endswith("Z") or not zone else ZoneInfo(zone)
            found.add(moment.replace(tzinfo=tz).astimezone(timezone.utc))
    return found


def first_start(event: dict) -> datetime | None:
    """The first moment at or after starts_at that the rule actually produces."""
    rule = _rule(event)
    if rule is None:
        return event["starts_at"]
    start = event["starts_at"]
    if event["all_day"]:
        found = rule.after(start.replace(tzinfo=None), inc=True)
        return found.replace(tzinfo=timezone.utc) if found else None
    return rule.after(start.astimezone(ZoneInfo(event["timezone"])), inc=True)


def _local(event: dict, moment: datetime, tz) -> datetime:
    if event["all_day"]:
        return datetime.combine(moment.astimezone(timezone.utc).date(), time(), tz)
    return moment.astimezone(tz)


def occurrences(events: list[dict], start: datetime, end: datetime) -> list[dict]:
    """Everything that overlaps [start, end), in order, in `start`'s timezone."""
    tz = start.tzinfo
    replaced: dict[UUID, set[datetime]] = {}
    for event in events:
        if event["series_id"]:
            replaced.setdefault(event["series_id"], set()).add(event["original_start"])
    removed = {event["id"] for event in events if event["deleted"]}
    found = []

    def add(event: dict, starts: datetime, original: datetime) -> None:
        length = event["ends_at"] - event["starts_at"]
        begin = _local(event, starts, tz)
        finish = _local(event, starts + length, tz)
        if begin < end and finish > start:
            found.append({"event": event, "start": begin, "end": finish, "original": original})

    for event in events:
        if event["deleted"] or event["cancelled"] or event["series_id"] in removed:
            continue
        rule = None if event["series_id"] else _rule(event)
        if rule is None:
            add(event, event["starts_at"], event["original_start"] or event["starts_at"])
            continue
        skip = replaced.get(event["id"], set()) | _excluded(event)
        length = event["ends_at"] - event["starts_at"]
        low, high = start - length - timedelta(days=1), end + timedelta(days=1)
        if event["all_day"]:
            low, high = (d.astimezone(timezone.utc).replace(tzinfo=None) for d in (low, high))
        for moment in rule.between(low, high, inc=True):
            if event["all_day"]:
                moment = moment.replace(tzinfo=timezone.utc)
            if moment not in skip:
                add(event, moment, moment)
    return sorted(found, key=lambda o: (o["start"], o["event"]["title"]))


def overlapping(events: list[dict], occurrence: dict) -> list[str]:
    """Titles of other timed events that clash. All-day events don't count."""
    if occurrence["event"]["all_day"]:
        return []
    own = {occurrence["event"]["id"], occurrence["event"]["series_id"]} - {None}
    return [
        other["event"]["title"]
        for other in occurrences(events, occurrence["start"], occurrence["end"])
        if not other["event"]["all_day"]
        and not own & {other["event"]["id"], other["event"]["series_id"]}
    ]


class FixedDay(Exception):
    """The series is pinned to a day that can't be shifted, e.g. the second Friday."""


def _previous(rows: list[dict], target: dict) -> tuple[UUID, dict | None]:
    """What undo should restore. A new exception is undone by restoring the occurrence as
    the series has it: removing the row would hide that day once Google knows about it."""
    stored = next((r for r in rows if r["id"] == target["id"]), None)
    return target["id"], stored or (dict(target) if target["series_id"] else None)


def _target(rows: list[dict], occurrence: dict, series: bool) -> tuple[dict, dict | None]:
    """The row to change (the event, its series, or a new exception) and its series."""
    event = occurrence["event"]
    master = next((r for r in rows if r["id"] == event["series_id"]), None) if event["series_id"] else event
    if series:
        return master, master
    if event["recurrence"] and not event["series_id"]:
        original = occurrence["original"]
        return new_event(
            event["title"], original, original + (event["ends_at"] - event["starts_at"]),
            event["timezone"], location=event["location"], all_day=event["all_day"],
            series_id=event["id"], original_start=original, calendar_id=event["calendar_id"],
        ), master
    return event, master


async def cancel(conn, rows: list[dict], occurrence: dict, series: bool) -> list:
    """Cancel an event, a series, or one occurrence. Returns what undo needs."""
    target, master = _target(rows, occurrence, series)
    undo = [_previous(rows, target)]
    if series:
        undo += [(r["id"], r) for r in rows if r["series_id"] == master["id"]]
        await remove_event(conn, master)
    elif target["series_id"]:
        await save_event_db(conn, {**target, "cancelled": True, "dirty": True})
    else:
        await remove_event(conn, target)
    return undo


async def change(
    conn, rows: list[dict], occurrence: dict, series: bool, starts_at: datetime, ends_at: datetime,
    all_day: bool, *, retime: bool = True, recurrence: list[str] | None = None, **details,
) -> tuple[dict, list]:
    """Move or edit. `starts_at` and `ends_at` are the occurrence's new times; `details` may
    hold a title and location. Returns the saved row and what undo needs."""
    target, master = _target(rows, occurrence, series)
    undo = [_previous(rows, target)]
    exceptions = [r for r in rows if series and r["series_id"] == master["id"]]
    changed = {**target, **details, "dirty": True}
    if recurrence is not None:
        changed["recurrence"] = recurrence

    if retime and series:
        # Shift the series by the same number of days, at the new clock time.
        zone = timezone.utc if all_day else ZoneInfo(master["timezone"])
        shift = (starts_at.astimezone(zone).date() - occurrence["original"].astimezone(zone).date()).days
        if shift and recurrence is None:
            if any(re.search(r"BYMONTHDAY|BYSETPOS|BYDAY=[^;]*\d", line) for line in master["recurrence"]):
                raise FixedDay
            changed["recurrence"] = [
                re.sub(r"BYDAY=([A-Z,]+)", lambda m: "BYDAY=" + ",".join(
                    DAY_CODES[(DAY_CODES.index(d) + shift) % 7] for d in m[1].split(",")), line)
                for line in master["recurrence"]
            ]
        first = master["starts_at"].astimezone(zone)
        moved = datetime.combine(first.date() + timedelta(days=shift), starts_at.astimezone(zone).time(), zone)
        changed.update(starts_at=moved, ends_at=moved + (ends_at - starts_at), all_day=all_day)
    elif retime:
        changed.update(starts_at=starts_at, ends_at=ends_at, all_day=all_day)
    elif recurrence is not None:
        changed.update(starts_at=target["starts_at"], ends_at=target["ends_at"])

    if recurrence is not None and changed["recurrence"]:
        actual = first_start(changed) or changed["starts_at"]
        changed.update(starts_at=actual, ends_at=actual + (changed["ends_at"] - changed["starts_at"]))

    for exception in exceptions:
        undo.append((exception["id"], exception))
        if retime or recurrence is not None:
            # Old one-off changes no longer line up with the new times.
            await delete_event_db(conn, exception["id"])
        elif details:
            await save_event_db(conn, {**exception, **details, "dirty": True})
    await save_event_db(conn, changed)
    return changed, undo
