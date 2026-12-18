"""Reminder storage, plus the actions shared by the chat and the alert buttons."""
from datetime import datetime, timedelta, timezone
from uuid import UUID
from zoneinfo import ZoneInfo

import asyncpg

from app.reminder_time import next_occurrence

_COLUMNS = "id, content, due_at, anchor_at, repeat, timezone, snoozed_until, completed_at"


async def create_reminder_db(
    conn: asyncpg.Connection,
    content: str,
    due_at: datetime,
    repeat: str | None,
    timezone_name: str,
) -> dict:
    row = await conn.fetchrow(
        f"""
        insert into reminders (content, due_at, anchor_at, repeat, timezone)
        values ($1, $2, $2, $3, $4)
        returning {_COLUMNS}
        """,
        content,
        due_at,
        repeat,
        timezone_name,
    )
    return dict(row)


async def get_reminder_db(conn: asyncpg.Connection, reminder_id: UUID) -> dict | None:
    row = await conn.fetchrow(f"select {_COLUMNS} from reminders where id = $1", reminder_id)
    return dict(row) if row else None


async def list_reminders_db(conn: asyncpg.Connection) -> list[dict]:
    """All reminders not yet completed, soonest first."""
    rows = await conn.fetch(
        f"""
        select {_COLUMNS} from reminders
        where completed_at is null
        order by coalesce(snoozed_until, due_at) asc
        """
    )
    return [dict(row) for row in rows]


async def list_due_reminders_db(conn: asyncpg.Connection) -> list[dict]:
    """Reminders that should be alerting now, including ones missed while the app was closed."""
    rows = await conn.fetch(
        f"""
        select {_COLUMNS} from reminders
        where completed_at is null and coalesce(snoozed_until, due_at) <= now()
        order by coalesce(snoozed_until, due_at) asc
        """
    )
    return [dict(row) for row in rows]


async def update_reminder_db(conn: asyncpg.Connection, reminder: dict) -> None:
    """Write back every mutable field. Also used to restore a previous version on undo."""
    await conn.execute(
        """
        update reminders
        set due_at = $2, anchor_at = $3, snoozed_until = $4, completed_at = $5,
            content = $6, repeat = $7, timezone = $8
        where id = $1
        """,
        reminder["id"],
        reminder["due_at"],
        reminder["anchor_at"],
        reminder["snoozed_until"],
        reminder["completed_at"],
        reminder["content"],
        reminder["repeat"],
        reminder["timezone"],
    )


async def delete_reminder_db(conn: asyncpg.Connection, reminder_id: UUID) -> None:
    await conn.execute("delete from reminders where id = $1", reminder_id)


async def edit_reminder(
    conn: asyncpg.Connection,
    reminder: dict,
    content: str,
    due_at: datetime | None,
    repeat: str | None,
    timezone_name: str,
) -> None:
    """Apply an edit from the panel. The schedule only restarts if time or repeat changed,
    so fixing a typo keeps a snooze and the original monthly day."""
    changed = {**reminder, "content": " ".join(content.split()), "repeat": repeat}
    if due_at or repeat != reminder["repeat"]:
        tz = ZoneInfo(timezone_name if due_at else reminder["timezone"])
        start = (due_at or reminder["due_at"]).astimezone(tz)
        if repeat == "weekdays" and start.weekday() >= 5:
            start = next_occurrence(start, repeat, start)
        changed.update(due_at=start, anchor_at=start, snoozed_until=None, timezone=tz.key)
    await update_reminder_db(conn, changed)


async def dismiss_reminder(conn: asyncpg.Connection, reminder: dict) -> None:
    """Finish the current alert. A one-time reminder is deleted; a repeating one
    moves on to its next occurrence."""
    if not reminder["repeat"]:
        await delete_reminder_db(conn, reminder["id"])
        return
    now = datetime.now(timezone.utc)
    changed = {**reminder, "snoozed_until": None}
    if reminder["due_at"] <= now:
        tz = ZoneInfo(reminder["timezone"])
        changed["due_at"] = next_occurrence(
            reminder["anchor_at"].astimezone(tz), reminder["repeat"], now
        )
    await update_reminder_db(conn, changed)


async def snooze_reminder(conn: asyncpg.Connection, reminder: dict, seconds: int) -> datetime:
    until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    await update_reminder_db(conn, {**reminder, "snoozed_until": until})
    return until
