"""Turns a chat or voice message into a reminder action and a spoken-style reply.
Common phrasings are recognised in code; the LLM only classifies the unusual ones."""
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import asyncpg

from app import agent, reminders
from app.reminder_time import When, describe, next_occurrence, parse, resolve

_POLITE = r"^\W*(?:(?:hey|ok|okay|hi)\b\W*)?(?:jarvis\b\W*)?(?:(?:can|could|will|would) you\b\W*)?(?:please\b\W*)?"
_MENTIONS = re.compile(r"\bremind(?:er|ers)?\b|\bsnooze\b|\bwhat do i have\b|\bon my (?:agenda|schedule)\b", re.I)
_FOLLOW_UP = re.compile(r"\b(?:push|move|reschedule|cancel|delete|remove|change) (?:it|that)\b", re.I)
_CREATE = re.compile(
    _POLITE + r"(?:remind me\b(?! (?:of|what|who|how|why|where)\b)"
    r"|(?:set|create|add|make)(?: me)? (?:a |an |another )?(?:\w+ )?reminder\b)", re.I)
_LIST = re.compile(
    _POLITE + r"(?:what do i have\b|what(?:'s| is) on my (?:agenda|schedule)\b"
    r"|(?:what|which|list|show|read|tell me|do i have)\b.*\breminders?\b)", re.I)
_CANCEL = re.compile(_POLITE + r"(?:cancel|delete|remove)\b", re.I)
_MOVE = re.compile(_POLITE + r"(?:move|push|reschedule|change|postpone)\b", re.I)
_SNOOZE = re.compile(_POLITE + r"snooze\b", re.I)
_NEVER_MIND = re.compile(r"^\W*(?:never ?mind|cancel|forget it|no\b|stop)", re.I)
# Words that don't help identify which reminder is meant.
_FILLER = set(
    "a an the my me i to for of on at in by about that this it one reminder reminders remind please "
    "jarvis hey ok okay can could you cancel delete remove move push reschedule change postpone snooze "
    "back later until and".split()
)

CLASSIFY_PROMPT = """
You classify one message sent to a personal assistant.

Intents:
- "create": the user asks to be reminded of something in the future
- "list": the user asks which reminders they have
- "cancel": the user wants an existing reminder removed
- "move": the user wants an existing reminder at another time
- "none": anything else, including talking ABOUT reminders or memories

"subject" is the thing to be reminded of, copied from the message without any
date or time words. Use "" for "list" and "none".

Return ONLY valid JSON in this exact shape:
{"intent": "create", "subject": "call the dentist"}
""".strip()


@dataclass
class Outcome:
    reply: str
    undo_token: str | None = None


# Short-lived conversational state. Losing it on restart is harmless.
_waiting: dict[UUID, dict] = {}   # Jarvis asked "when?" or "which one?"
_last: dict[UUID, UUID] = {}      # the reminder "it" refers to
_undo: dict[str, tuple[UUID, dict | None]] = {}


def _remember_undo(reminder_id: UUID, previous: dict | None) -> str:
    token = str(uuid4())
    _undo[token] = (reminder_id, previous)
    while len(_undo) > 50:
        _undo.pop(next(iter(_undo)))
    return token


async def undo(conn: asyncpg.Connection, token: str) -> bool:
    """Reverse one chat action: delete what was created, or restore what was changed."""
    entry = _undo.pop(token, None)
    if entry is None:
        return False
    reminder_id, previous = entry
    if previous is None:
        await reminders.delete_reminder_db(conn, reminder_id)
    else:
        await reminders.update_reminder_db(conn, previous)
    return True


async def classify(message: str) -> tuple[str, str]:
    try:
        response = await agent.get_memory_provider().generate(
            CLASSIFY_PROMPT, [{"role": "user", "content": message}]
        )
        match = re.search(r"\{[\s\S]*\}", response)
        data = json.loads(match.group(0)) if match else {}
        intent = data.get("intent")
        if intent not in ("create", "list", "cancel", "move"):
            return "none", ""
        return intent, str(data.get("subject") or "").strip()
    except Exception as error:
        print(f"[reminders] classification failed: {error}")
        return "none", ""


def _subject(rest: str) -> str:
    """What is left of a create request once the command words are removed."""
    text = _CREATE.sub("", rest, count=1)
    text = re.sub(r"^\W*(?:(?:to|that|about|for|of)\b)?", "", text, flags=re.I)
    text = re.sub(r"(?:\W+(?:please|at|on|and|to))*\W*$", "", text, flags=re.I)
    return text.strip(" ,.!?")


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9']+", text.lower())) - _FILLER


def _named(reminder: dict, now: datetime) -> str:
    when = describe(reminder["due_at"], now, reminder["repeat"])
    if reminder["snoozed_until"]:
        when += f", snoozed until {describe(reminder['snoozed_until'], now)}"
    return f'"{reminder["content"]}" ({when})'


async def handle_message(
    conn: asyncpg.Connection,
    conversation_id: UUID,
    message: str,
    timezone_name: str | None,
    now: datetime | None = None,
) -> Outcome | None:
    """Return the reply for a reminder request, or None to let normal chat answer."""
    try:
        tz = ZoneInfo(timezone_name or "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    tz_name = tz.key

    waiting = _waiting.pop(conversation_id, None)
    if waiting:
        outcome = await _answer(conn, conversation_id, message, waiting, now, tz_name)
        if outcome:
            return outcome

    follow_up = conversation_id in _last and _FOLLOW_UP.search(message)
    if not (_MENTIONS.search(message) or follow_up):
        return None

    subject = None
    if _SNOOZE.search(message):
        intent = "snooze"
    elif _CREATE.search(message):
        intent = "create"
    elif _LIST.search(message):
        intent = "list"
    elif _CANCEL.search(message):
        intent = "cancel"
    elif _MOVE.search(message):
        intent = "move"
    else:
        intent, subject = await classify(message)
        if intent == "none":
            return None

    try:
        if intent == "create":
            return await _create(conn, conversation_id, message, subject, now, tz_name)
        if intent == "list":
            return await _list(conn, message, now)
        return await _change(conn, conversation_id, intent, message, now)
    except asyncpg.PostgresError as error:
        print(f"[reminders] database error: {error}")
        return Outcome("I couldn't access your reminders, so nothing was changed.")


async def _create(conn, conversation_id, message, subject, now, tz_name) -> Outcome:
    when = parse(message, now)
    if when.unsupported:
        return Outcome(
            "I can't schedule that pattern yet. I can repeat daily, on weekdays, "
            "weekly on one day, monthly or yearly."
        )
    # Trust the LLM's subject only if its words really are in the message.
    if not subject or not _words(subject) <= _words(message):
        subject = _subject(when.rest)
    if not subject:
        _waiting[conversation_id] = {"kind": "subject", "message": message}
        return Outcome("What should I remind you about?")

    due = resolve(when, now)
    if due is None:
        _waiting[conversation_id] = {"kind": "time", "message": message, "subject": subject}
        return Outcome(f'When should I remind you about "{subject}"?')
    if due <= now:
        _waiting[conversation_id] = {"kind": "time", "message": subject, "subject": subject}
        return Outcome(f"{describe(due, now).capitalize()} has already passed. When instead?")

    reminder = await reminders.create_reminder_db(conn, subject, due, when.repeat, tz_name)
    _last[conversation_id] = reminder["id"]
    return Outcome(
        f'Reminder set: "{subject}", {describe(due, now, when.repeat)}.',
        _remember_undo(reminder["id"], None),
    )


async def _answer(conn, conversation_id, message, waiting, now, tz_name) -> Outcome | None:
    """Handle the reply to a question Jarvis asked. None means it wasn't an answer."""
    if _NEVER_MIND.search(message):
        return Outcome("Okay, I'll leave it.")
    if waiting["kind"] == "subject":
        return await _create(conn, conversation_id, f"{waiting['message']} to {message}", None, now, tz_name)
    if waiting["kind"] == "time":
        # A bare "6" or "6:30" is a time here.
        answer = re.sub(r"^\W*(?=\d{1,2}(?::\d{2})?\W*$)", "at ", message)
        if not parse(answer, now).has_any:
            return None
        return await _create(
            conn, conversation_id, f"{waiting['message']} {answer}", waiting["subject"], now, tz_name
        )
    if waiting["kind"] == "new_time":
        answer = re.sub(r"^\W*(?=\d{1,2}(?::\d{2})?\W*$)", "at ", message)
        if not parse(answer, now, moving=True).has_any:
            return None
        return await _apply(conn, conversation_id, "move", answer, waiting["reminder"], now)
    # "which one?"
    words = _words(message)
    matches = [r for r in waiting["matches"] if words & _words(r["content"])]
    if len(matches) != 1:
        return None
    return await _apply(conn, conversation_id, waiting["intent"], waiting["message"], matches[0], now)


async def _list(conn, message, now) -> Outcome:
    when = parse(message, now)
    first = last = None
    if when.day:
        first = last = when.day
    elif when.weekday is not None:
        first = last = now.date() + timedelta(days=(when.weekday - now.weekday()) % 7)
    elif re.search(r"\bthis week\b", message, re.I):
        first, last = now.date(), now.date() + timedelta(days=6)

    entries = await _entries(conn, first, last, now)
    if not entries:
        return Outcome("You have no reminders for then." if first else "You have no reminders.")
    lines = "\n".join(f"- {text}" for _, text in sorted(entries, key=lambda e: e[0]))
    return Outcome(f"Here's what you have:\n{lines}")


async def _entries(conn, first, last, now) -> list[tuple[datetime, str]]:
    """(time, description) per reminder, between two dates or all of them if `first` is None."""
    entries = []
    for reminder in await reminders.list_reminders_db(conn):
        due = (reminder["snoozed_until"] or reminder["due_at"]).astimezone(now.tzinfo)
        if first is None:
            entries.append((due, _named(reminder, now)))
            continue
        # Overdue reminders count as today's. Repeats are expanded into the range.
        if first == now.date():
            due = max(due, now)
        while due.date() <= last:
            if due.date() >= first:
                entries.append((due, f'"{reminder["content"]}" ({describe(due, now)})'))
                break
            if not reminder["repeat"]:
                break
            anchor = reminder["anchor_at"].astimezone(ZoneInfo(reminder["timezone"]))
            due = next_occurrence(anchor, reminder["repeat"], due).astimezone(now.tzinfo)
    return entries


async def _change(conn, conversation_id, intent, message, now) -> Outcome:
    """Find which reminder is meant, then cancel, move or snooze it."""
    pending = await reminders.list_reminders_db(conn)
    if not pending:
        return Outcome("You have no reminders.")

    # For a move, the words after "to" are the new time, not the name.
    name = re.split(r"\b(?:to|until|by)\b", message, maxsplit=1)[0] if intent == "move" else message
    words = _words(parse(name, now, moving=True).rest)
    matches = [r for r in pending if words & _words(r["content"])]
    if matches:
        best = max(len(words & _words(r["content"])) for r in matches)
        matches = [r for r in matches if len(words & _words(r["content"])) == best]
    elif not words:
        ringing = [r for r in pending if (r["snoozed_until"] or r["due_at"]) <= now]
        recent = [r for r in pending if r["id"] == _last.get(conversation_id)]
        if intent == "snooze":
            matches = ringing or recent
        else:
            matches = recent
        if not matches and len(pending) == 1:
            matches = pending

    if len(matches) != 1:
        options = matches or pending
        _waiting[conversation_id] = {
            "kind": "which", "intent": intent, "message": message, "matches": options,
        }
        listed = "\n".join(f"- {_named(r, now)}" for r in options)
        return Outcome(f"Which one do you mean?\n{listed}")
    return await _apply(conn, conversation_id, intent, message, matches[0], now)


async def _apply(conn, conversation_id, intent, message, reminder, now) -> Outcome:
    _last[conversation_id] = reminder["id"]
    content = reminder["content"]

    if intent == "cancel":
        await reminders.update_reminder_db(conn, {**reminder, "completed_at": now})
        series = " and all its repeats" if reminder["repeat"] else ""
        return Outcome(f'Cancelled "{content}"{series}.', _remember_undo(reminder["id"], reminder))

    when = parse(message, now, moving=True)
    if intent == "snooze":
        duration = when.delta or when.shift
        if duration is None and when.has_any:
            until = resolve(when, now)
        else:
            until = now + (duration or timedelta(minutes=10))
        if until is None or until <= now:
            return Outcome(f'I didn\'t catch how long to snooze "{content}".')
        await reminders.update_reminder_db(conn, {**reminder, "snoozed_until": until})
        return Outcome(
            f'Snoozed "{content}" until {describe(until, now)}.',
            _remember_undo(reminder["id"], reminder),
        )

    due = resolve(when, now, previous=reminder["snoozed_until"] or reminder["due_at"])
    if due is None or due <= now:
        _waiting[conversation_id] = {"kind": "new_time", "reminder": reminder}
        return Outcome(f'What new time should "{content}" have?')
    repeat = reminder["repeat"]
    await reminders.update_reminder_db(
        conn, {**reminder, "due_at": due, "anchor_at": due, "snoozed_until": None}
    )
    return Outcome(
        f'Moved "{content}" to {describe(due, now, repeat)}.',
        _remember_undo(reminder["id"], reminder),
    )
