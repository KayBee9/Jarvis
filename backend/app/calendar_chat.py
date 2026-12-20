"""Turns a chat or voice message into a calendar action and a spoken-style reply.
Date parsing, confirmations and undo follow reminder_chat; this adds what events need
on top: end times, all-day events, locations and RRULE patterns."""
import json
import re
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import asyncpg

from app import agent, calendar_events as store, event_reminders, google_sync, reminder_chat
from app.reminder_chat import Outcome, _NEVER_MIND, _POLITE, _words
from app.reminder_time import (
    MONTHS, WEEKDAYS, When, _DAY, _MONTH, _NUM, _UNIT, _duration, _number, describe, parse, resolve,
)

_NOUN = re.compile(r"\b(?:calendar|events?|appointments?|meetings?)\b", re.I)
_REMINDER = re.compile(r"\bremind(?:er|ers)?\b|\bsnooze\b", re.I)
_OTHER_THINGS = re.compile(r"\b(?:lists?|memor\w*|notes?)\b", re.I)
_SYNC = re.compile(_POLITE + r"(?:sync|synchroni[sz]e|refresh|update)\b.*\bcalendar\b", re.I)
_CREATE = re.compile(_POLITE + r"(?:add|schedule|book|put|create|set up|new)\b", re.I)
_CANCEL = re.compile(_POLITE + r"(?:cancel|delete|remove)\b", re.I)
_MOVE = re.compile(_POLITE + r"(?:move|push|reschedule|change|postpone)\b", re.I)
_LIST = re.compile(
    _POLITE + r"(?:what(?:'s| is) (?:on|in) my calendar\b|do i have (?:anything|any (?:events?|meetings?|appointments?))\b"
    r"|any (?:events?|meetings?|appointments?)\b"
    r"|(?:what|which|list|show|read|tell me|do i have)\b.*\b(?:calendar|events?|appointments?|meetings?)\b)", re.I)
_PRONOUN = re.compile(r"\b(?:it|that)\b", re.I)
_SERIES = re.compile(r"\b(?:series|all of (?:them|it)|all (?:the )?repeats|every one)\b|^\W*all\b", re.I)
_SINGLE = re.compile(r"\b(?:just|only|this one|that one|single|once)\b|^\W*(?:this|one)\b", re.I)

_CODES = store.DAY_CODES
_AMOUNT = rf"(?:{_NUM}) (?:{_UNIT})|half an hour"
_BEFORE = re.compile(
    _POLITE + rf"remind me (?:(?P<amount>{_AMOUNT}) before (?:(?:the|my) )?(?P<name>.+?)"
    rf"|(?:about |of )?(?:(?:the|my) )?(?P<late_name>.+?) (?P<late_amount>{_AMOUNT}) before)\W*$", re.I)
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "last": -1}

CLASSIFY_PROMPT = """
You classify one message sent to a personal assistant.

Intents:
- "create": the user wants something put in their calendar
- "list": the user asks what is in their calendar
- "cancel": the user wants an existing event removed
- "move": the user wants an existing event at another time
- "none": anything else, including talking ABOUT meetings or events

"subject" is the name of the event, copied from the message without any date or
time words. Use "" for "list" and "none".

Return ONLY valid JSON in this exact shape:
{"intent": "create", "subject": "dentist appointment"}
""".strip()

# Short-lived conversational state, like the reminders'.
_waiting: dict[UUID, dict] = {}
_last: dict[UUID, UUID] = {}
_undo: dict[str, list[tuple[UUID, dict | None]]] = {}


def _remember_undo(previous: list[tuple[UUID, dict | None]]) -> str:
    token = str(uuid4())
    _undo[token] = previous
    while len(_undo) > 50:
        _undo.pop(next(iter(_undo)))
    return token


async def undo(conn: asyncpg.Connection, token: str) -> bool:
    """Reverse one chat action, including one that has been synced since."""
    entry = _undo.pop(token, None)
    if entry is None:
        return False
    rows = {r["id"]: r for r in await store.list_events_db(conn)}
    for event_id, previous in entry:
        current = rows.get(event_id)
        if previous is None:
            if current:
                await store.remove_event(conn, current)
            continue
        restored = {**previous, "dirty": True, "google_etag": None}
        if current:
            restored.update(google_id=current["google_id"], calendar_id=current["calendar_id"])
        await store.save_event_db(conn, restored)
    await event_reminders.refresh_safely(conn)
    return True


def _event_when(message: str, now: datetime, moving: bool = False) -> tuple[When, dict]:
    """parse(), after taking out the phrases only events use."""
    extra = {"end": None, "length": None, "all_day": False, "rrule": None, "unsupported": False}
    text = re.sub(r"\b([ap])\.\s?m\.?", r"\1m", message, flags=re.I)

    def take(pattern: str, put: str = " ") -> re.Match | None:
        nonlocal text
        match = re.search(pattern, text, flags=re.I)
        if match:
            text = text[: match.start()] + match.expand(put) + text[match.end():]
        return match

    # "at 3.30", as speech-to-text may write it.
    text = re.sub(r"\b(at|to|from|until|till|between) (\d{1,2})\.([0-5]\d)\b", r"\1 \2:\3", text, flags=re.I)

    if take(r"\b(?:as an? )?all[- ]day\b"):
        extra["all_day"] = True

    # Repeats that need more than the five reminder patterns.
    other = r"(other|second|two|three|\d+)"
    if m := take(rf"\b(?:on )?(?:the )?(first|second|third|fourth|last) ({_DAY}) of (?:the|every|each) month\b"
                 rf"|\bevery month on the (first|second|third|fourth|last) ({_DAY})\b", r" on \2\4 "):
        nth, day = m[1] or m[3], (m[2] or m[4]).lower()
        extra["rrule"] = f"FREQ=MONTHLY;BYDAY={_ORDINALS[nth.lower()]}{_CODES[WEEKDAYS.index(day)]}"
    elif m := take(rf"\bevery {other} ({_DAY}|weekday|day|week|month|year)s?\b", r" \2 "):
        step = {"other": 2, "second": 2}.get(m[1].lower()) or _number(m[1].lower())
        unit = m[2].lower()
        if unit in WEEKDAYS:
            text = re.sub(rf"\b{unit}\b", f"on {unit}", text, count=1, flags=re.I)
            extra["rrule"] = f"FREQ=WEEKLY;INTERVAL={step};BYDAY={_CODES[WEEKDAYS.index(unit)]}"
        elif unit == "weekday":
            extra["unsupported"] = True
        else:
            text = re.sub(rf"\b{unit}\b", " ", text, count=1, flags=re.I)
            frequency = {"day": "DAILY", "week": "WEEKLY", "month": "MONTHLY", "year": "YEARLY"}[unit]
            extra["rrule"] = f"FREQ={frequency};INTERVAL={step}"
    elif take(r"\bfortnightly\b"):
        extra["rrule"] = "FREQ=WEEKLY;INTERVAL=2"
    elif take(r"\bevery weekend\b"):
        extra["rrule"] = "FREQ=WEEKLY;BYDAY=SA,SU"
    elif m := take(rf"\bevery ((?:{_DAY})(?:(?:\s*,\s*(?:and )?| and )(?:{_DAY}))+)\b"):
        days = [d.lower() for d in re.findall(_DAY, m[1], flags=re.I)]
        extra["rrule"] = "FREQ=WEEKLY;BYDAY=" + ",".join(_CODES[WEEKDAYS.index(d)] for d in days)

    # Lengths
    if take(r"\bfor half an hour\b"):
        extra["length"] = timedelta(minutes=30)
    elif m := take(rf"\bfor ({_NUM}) ({_UNIT})( and a half)?\b"):
        extra["length"] = _duration(m[1], m[2])
        if m[3]:
            extra["length"] += _duration("1", m[2]) / 2

    # "from May 1 to May 5"
    date_words = rf"(?:(?:{_MONTH}) \d{{1,2}}(?:st|nd|rd|th)?|(?:the )?\d{{1,2}}(?:st|nd|rd|th)? (?:of )?(?:{_MONTH})|{_DAY})"
    if not moving and re.search(r"\bfrom\b", text, re.I):
        if m := take(rf"\b(?:to|until|till|through) ({date_words})\b"):
            extra["last_day"] = parse(f"on {m[1]}", now)
            take(rf"\bfrom (?={date_words})", " on ")

    # "3 to 4pm", "from 10:30 until 12"
    clock = r"(\d{1,2})(?::(\d{2}))? ?(am|pm)?"
    if m := re.search(rf"\b(?:(from|between|at) )?{clock} ?(?:-|–|\bto\b|\buntil\b|\btill\b|\band\b) ?{clock}(?![\w:])", text, re.I):
        lead, h1, m1, a1, h2, m2, a2 = m.groups()
        joined_by_and = re.search(r"\band\b", m[0], re.I)
        said = parse(text[: m.start()] + text[m.end():], now)
        on_a_day = (said.day or said.weekday is not None) and int(h1) <= 12 and int(h2) <= 12
        looks_like_times = (lead and lead.lower() != "at") or a1 or a2 or m1 or m2 or on_a_day
        if looks_like_times and (not joined_by_and or (lead or "").lower() == "between"):
            if not a1 and a2 and int(h1) <= 12:
                # "3 to 4pm" shares the pm; "11 to 1pm" does not.
                same = int(h1) % 12 <= int(h2) % 12
                a1 = a2 if same else ("am" if a2.lower() == "pm" else "pm")
            extra["end"] = (int(h2), int(m2 or 0), (a2 or "").lower() or None)
            start = f"{h1}:{m1 or '00'}{a1 or ''}"
            text = f"{text[:m.start()]} at {start} {text[m.end():]}"

    if moving:
        text = re.sub(r"\bfrom (?=at \d)", " ", text, flags=re.I)
    when = parse(text, now, moving=moving)
    if extra["rrule"]:
        # So the helper reads "at 10" as for any repeat, not as the next 10 o'clock today.
        when.repeat = "custom"
    extra["unsupported"] = extra["unsupported"] or when.unsupported
    return when, extra


def _end_after(start: datetime, end: tuple[int, int, str | None]) -> datetime | None:
    hour, minute, meridiem = end
    if hour > 23 or minute > 59:
        return None
    if meridiem:
        hours = [hour % 12 + (12 if meridiem == "pm" else 0)]
    else:
        hours = [hour % 12, hour % 12 + 12] if 1 <= hour <= 12 else [hour]
    for days in (0, 1):
        for h in hours:
            candidate = datetime.combine(start.date() + timedelta(days=days), time(h, minute), start.tzinfo)
            if candidate > start:
                return candidate
    return None


def _title(rest: str) -> tuple[str, str | None]:
    """What is left of a create request, split into a name and a location."""
    text = _CREATE.sub("", rest, count=1)
    text = re.sub(r"\b(?:to|on|in|into) (?:my |the )?calendar\b", " ", text, flags=re.I)
    text = re.sub(r"^\W*(?:(?:a|an|the) )?(?:new )?(?:calendar )?(?:(?:event|entry)\b(?: (?:called|named|for|titled)\b)?)?", "", text, flags=re.I)
    text = re.sub(r"^\W*(?:a|an)\b", "", text, flags=re.I)
    text = " ".join(text.split())
    text = re.sub(r"(?:\W+(?:please|at|on|and|to|from|for))*\W*$", "", text, flags=re.I).strip(" ,.!?")
    place = re.match(r"(.+?)\s+at (.+)$", text, flags=re.I)
    return (place[1], place[2]) if place else (text, None)


def _spoken_rule(rule: str) -> str:
    parts = dict(p.split("=", 1) for p in rule.removeprefix("RRULE:").split(";"))
    unit = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}.get(parts.get("FREQ"))
    if not unit:
        return "repeating"
    step = int(parts.get("INTERVAL", 1))
    text = f"every {unit}" if step == 1 else f"every {step} {unit}s"
    days = parts.get("BYDAY", "")
    if days == "MO,TU,WE,TH,FR" and step == 1:
        return "every weekday"
    names = []
    for day in filter(None, days.split(",")):
        name = WEEKDAYS[_CODES.index(day[-2:])].title()
        nth = next((word for word, n in _ORDINALS.items() if str(n) == day[:-2]), None)
        names.append(f"the {nth} {name}" if nth else name)
    return f"{text} on {' and '.join(names)}" if names else text


def _span(occurrence: dict, now: datetime) -> str:
    start, end = occurrence["start"], occurrence["end"]
    if occurrence["event"]["all_day"]:
        day = describe(start, now).split(" at ")[0]
        last = end - timedelta(days=1)
        if last.date() > start.date():
            day += f" to {describe(last, now).split(' at ')[0]}"
        return f"{day}, all day"
    until = describe(end, now)
    if end.date() == start.date():
        until = until.split(" at ")[1]
    return f"{describe(start, now)} to {until}"


def _named(occurrence: dict, now: datetime) -> str:
    event = occurrence["event"]
    where = f", at {event['location']}" if event["location"] else ""
    return f'"{event["title"]}" ({_span(occurrence, now)}{where})'


async def _classify(message: str) -> tuple[str, str]:
    try:
        response = await agent.get_memory_provider().generate(
            CLASSIFY_PROMPT, [{"role": "user", "content": message}]
        )
        data = json.loads(re.search(r"\{[\s\S]*\}", response).group(0))
        intent = data.get("intent")
        if intent not in ("create", "list", "cancel", "move"):
            return "none", ""
        return intent, str(data.get("subject") or "").strip()
    except Exception as error:
        print(f"[calendar] classification failed: {error}")
        return "none", ""


async def handle_message(
    conn: asyncpg.Connection,
    conversation_id: UUID,
    message: str,
    timezone_name: str | None,
    now: datetime | None = None,
) -> Outcome | None:
    """Return the reply for a calendar request, or None to let reminders or chat answer."""
    try:
        tz = ZoneInfo(timezone_name or "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    now = (now or datetime.now(timezone.utc)).astimezone(tz)

    try:
        outcome = await _handle(conn, conversation_id, message, tz, now)
        if outcome:
            await event_reminders.refresh_safely(conn, now)
        return outcome
    except asyncpg.PostgresError as error:
        print(f"[calendar] database error: {error}")
        return Outcome("I couldn't access your calendar, so nothing was changed.")


async def _handle(conn, conversation_id, message, tz, now) -> Outcome | None:
    waiting = _waiting.pop(conversation_id, None)
    if waiting:
        outcome = await _answer(conn, conversation_id, message, waiting, now)
        if outcome:
            return outcome
    # Jarvis asked a reminder question: the answer belongs there.
    if conversation_id in reminder_chat._waiting:
        return None
    if _SYNC.search(message):
        return await _sync(conn, tz.key)
    if _REMINDER.search(message):
        outcome = await _before_event(conn, conversation_id, message, now)
        if not outcome:
            _last.pop(conversation_id, None)  # "it" now means a reminder.
        return outcome
    return await _route(conn, conversation_id, message, now)


async def _route(conn, conversation_id, message, now) -> Outcome | None:
    listing = _LIST.search(message) or reminder_chat._LIST.search(message)
    if listing:
        return await _list(conn, message, now)

    other = _OTHER_THINGS.search(message) and not re.search(r"\bcalendar\b", message, re.I)
    noun = _NOUN.search(message)
    if other:
        return None
    if _CREATE.search(message):
        when, extra = _event_when(message, now)
        timed = when.has_any or extra["all_day"] or extra["rrule"] or extra["unsupported"]
        if noun or timed:
            return await _create(conn, conversation_id, message, None, now)
    elif _CANCEL.search(message) or _MOVE.search(message):
        intent = "cancel" if _CANCEL.search(message) else "move"
        return await _change(conn, conversation_id, intent, message, now)
    elif noun:
        intent, subject = await _classify(message)
        if intent == "create":
            return await _create(conn, conversation_id, message, subject, now)
        if intent == "list":
            return await _list(conn, message, now)
        if intent != "none":
            return await _change(conn, conversation_id, intent, message, now)
    return None


async def _sync(conn, tz_name) -> Outcome:
    try:
        result = await google_sync.sync(conn, tz_name)
    except google_sync.NotConfigured:
        return Outcome(
            "Google sync isn't set up yet. Fill in the four GOOGLE settings in .env, "
            "using a test calendar's ID rather than \"primary\"."
        )
    except asyncpg.PostgresError:
        raise
    except Exception as error:
        print(f"[calendar] sync failed: {error}")
        return Outcome("I couldn't sync with Google. Your calendar here is unchanged or partly updated; try again.")
    text = f"Synced. {result['received']} changes from Google, {result['sent']} sent to Google."
    if result["failed"]:
        text += f" {result['failed']} couldn't be sent and will be retried next time."
    return Outcome(text)


async def _list(conn, message, now) -> Outcome:
    """Events, plus reminders unless the question is only about events."""
    when = parse(message, now)
    first = last = None
    if when.day:
        first = last = when.day
    elif when.weekday is not None:
        first = last = now.date() + timedelta(days=(when.weekday - now.weekday()) % 7)
    elif re.search(r"\bthis week\b", message, re.I):
        first, last = now.date(), now.date() + timedelta(days=6)

    start = datetime.combine(first, time(), now.tzinfo) if first else now
    end = datetime.combine((last or now.date() + timedelta(days=13)) + timedelta(days=1), time(), now.tzinfo)
    rows = await store.list_events_db(conn)
    entries = [(o["start"], _named(o, now)) for o in store.occurrences(rows, start, end)]
    if not re.search(r"\b(?:events?|appointments?|meetings?)\b", message, re.I):
        entries += await reminder_chat._entries(conn, first, last, now)

    if not entries:
        return Outcome("You have nothing for then." if first else "You have nothing coming up.")
    lines = "\n".join(f"- {text}" for _, text in sorted(entries, key=lambda e: e[0]))
    heading = "Here's what you have:" if first else "Here's what's coming up (events for the next two weeks):"
    return Outcome(f"{heading}\n{lines}")


async def _create(conn, conversation_id, message, subject, now) -> Outcome:
    when, extra = _event_when(message, now)
    if extra["unsupported"] or (extra["rrule"] or when.repeat) and re.search(r"\buntil\b", when.rest, re.I):
        return Outcome("I can't schedule that pattern yet, so nothing was added.")

    title, location = _title(when.rest)
    if subject and _words(subject) <= _words(message):
        title = subject
    if not title:
        _waiting[conversation_id] = {"kind": "title", "message": message}
        return Outcome("What should I call it?")

    rule = extra["rrule"]
    if rule:
        pass  # Already spelled out.
    elif when.repeat == "weekdays":
        rule = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
    elif when.repeat == "weekly" and when.weekday is not None:
        rule = f"FREQ=WEEKLY;BYDAY={_CODES[when.weekday]}"
    elif when.repeat:
        rule = f"FREQ={when.repeat.upper()}"

    all_day = extra["all_day"] or not when.has_time
    dated = when.day or when.weekday is not None or rule
    if all_day and not dated:
        _waiting[conversation_id] = {"kind": "time", "message": message}
        return Outcome(f'When is "{title}"?')

    if all_day:
        day = when.day or now.date()
        if when.day is None and when.weekday is not None:
            day = now.date() + timedelta(days=(when.weekday - now.weekday()) % 7)
        final = day
        if "last_day" in extra:
            other = extra["last_day"]
            final = other.day or day + timedelta(days=(other.weekday - day.weekday()) % 7)
        elif extra["length"]:
            final = day + timedelta(days=max(extra["length"].days, 1) - 1)
        if final < day:
            return Outcome("That ends before it starts, so nothing was added.")
        start, end = store.utc_midnight(day), store.utc_midnight(final + timedelta(days=1))
    else:
        start = resolve(when, now)
        if start is None or (start <= now and not rule):
            again = f"add {title}" + (f" at {location}" if location else "")
            _waiting[conversation_id] = {"kind": "time", "message": again}
            return Outcome(f'When should "{title}" be? I need a time that hasn\'t passed.')
        end = _end_after(start, extra["end"]) if extra["end"] else start + (extra["length"] or timedelta(hours=1))
        if end is None:
            return Outcome("I didn't understand the end time, so nothing was added.")

    event = store.new_event(
        title, start, end, now.tzinfo.key, location=location, all_day=all_day,
        recurrence=[f"RRULE:{rule}"] if rule else [],
    )
    if rule:
        # Start on a day the rule produces, e.g. the next second Friday of a month.
        actual = store.first_start(event)
        event.update(starts_at=actual, ends_at=actual + (end - start))

    rows = await store.list_events_db(conn)
    await store.save_event_db(conn, event)
    _last[conversation_id] = event["id"]
    reminder_chat._last.pop(conversation_id, None)

    begin = event["starts_at"]
    occurrence = store.occurrences([event], _local_day(event, begin, now), _local_day(event, begin, now) + timedelta(days=1))[0]
    repeats = f", {_spoken_rule(rule)}, starting" if rule else ","
    place = f", at {location}" if location else ""
    return Outcome(
        f'Added to your calendar: "{title}"{repeats} {_span(occurrence, now)}{place}.'
        + _clash(rows + [event], occurrence),
        _remember_undo([(event["id"], None)]),
    )


def _local_day(event: dict, moment: datetime, now: datetime) -> datetime:
    """Midnight, in the user's zone, of the day an occurrence starts on."""
    local = moment.astimezone(timezone.utc if event["all_day"] else now.tzinfo)
    return datetime.combine(local.date(), time(), now.tzinfo)


def _clash(rows: list[dict], occurrence: dict) -> str:
    names = store.overlapping(rows, occurrence)
    return f" Note it overlaps with {' and '.join(dict.fromkeys(names))}." if names else ""


async def _change(conn, conversation_id, intent, message, now) -> Outcome | None:
    """Find which event is meant, then cancel or move it."""
    rows = await store.list_events_db(conn)
    upcoming = store.occurrences(rows, now, now + timedelta(days=400))
    # For a move, a day after "to" is the new one, not the one to move.
    name = re.split(r"\s(?:to|until|by)\s", message, maxsplit=1)[0] if intent == "move" else message
    named = parse(name, now, moving=True)
    words = _words(parse(message, now, moving=True).rest) - {"calendar", "event", "series", "all", "just", "only", "whole"}
    # Unless the calendar is mentioned, every remaining word must be in the title,
    # so "cancel my subscription with Sam" leaves "call with Sam" alone.
    strict = not _NOUN.search(message)

    scored = [
        (0 if strict and not words <= _words(o["event"]["title"]) else len(words & _words(o["event"]["title"])), o)
        for o in upcoming
    ]
    best = max((score for score, _ in scored), default=0)
    if best:
        matches = [o for score, o in scored if score == best]
    elif conversation_id in _last and (_PRONOUN.search(message) or _NOUN.search(message)):
        matches = [o for o in upcoming if _last.get(conversation_id) in (o["event"]["id"], o["event"]["series_id"])]
    else:
        matches = []

    day = named.day
    if day is None and named.weekday is not None:
        day = now.date() + timedelta(days=(named.weekday - now.weekday()) % 7)
    if day:
        matches = [o for o in matches if o["start"].date() == day]

    # One entry per event or series: its next occurrence.
    unique = {}
    for occurrence in matches:
        event = occurrence["event"]
        unique.setdefault(event["series_id"] or event["id"], occurrence)
    matches = list(unique.values())

    if not matches:
        if _NOUN.search(message):
            return Outcome("I couldn't find that in your calendar.")
        return None
    if len(matches) > 1:
        _waiting[conversation_id] = {"kind": "which", "intent": intent, "message": message, "matches": matches}
        listed = "\n".join(f"- {_named(o, now)}" for o in matches)
        return Outcome(f"Which one do you mean?\n{listed}")
    return await _apply(conn, conversation_id, intent, message, matches[0], now)


async def _apply(conn, conversation_id, intent, message, occurrence, now, scope=None) -> Outcome:
    rows = await store.list_events_db(conn)
    by_id = {r["id"]: r for r in rows}
    event = by_id.get(occurrence["event"]["id"])
    if event is None:
        return Outcome("That event is no longer there.")
    master = by_id.get(event["series_id"]) if event["series_id"] else event
    repeating = bool(master and master["recurrence"])
    title = event["title"]
    _last[conversation_id] = (master or event)["id"]
    reminder_chat._last.pop(conversation_id, None)

    if repeating:
        scope = scope or ("series" if _SERIES.search(message) else "one" if _SINGLE.search(message) else None)
        if scope is None:
            _waiting[conversation_id] = {"kind": "scope", "intent": intent, "message": message, "occurrence": occurrence}
            whole = "every one" if intent == "remind" else "the whole series"
            return Outcome(f'"{title}" repeats. Just the one {_span(occurrence, now)}, or {whole}?')
    series = repeating and scope == "series"
    occurrence = {**occurrence, "event": event}

    if intent == "remind":
        return await _remind(conn, conversation_id, message, rows, occurrence, master or event, series, now)

    if intent == "cancel":
        undo_entries = await store.cancel(conn, rows, occurrence, series)
        extra_text = " and all its repeats" if series else f" {_span(occurrence, now)}" if repeating else ""
        return Outcome(f'Cancelled "{title}"{extra_text}.', _remember_undo(undo_entries))

    when, extra = _event_when(message, now, moving=True)
    new_time = when.has_any or extra["end"] or extra["length"]
    old_start = occurrence["start"]
    old_length = occurrence["end"] - old_start
    if series:
        # Measure from where the series puts this occurrence, not from a one-off change to it.
        old_start = _local_day(master, occurrence["original"], now) if master["all_day"] \
            else occurrence["original"].astimezone(now.tzinfo)
    target = master if series else event
    start = resolve(when, now, previous=old_start) if when.has_any else (old_start if new_time else None)
    if start is None or (start <= now and not target["all_day"]) or not new_time:
        _waiting[conversation_id] = {"kind": "new_time", "occurrence": occurrence, "scope": scope}
        return Outcome(f'What new time should "{title}" have?')
    if extra["end"]:
        end = _end_after(start, extra["end"]) or start + old_length
    else:
        end = start + (extra["length"] or old_length)

    all_day = target["all_day"] and not when.has_time
    if all_day:
        days = max((end - start).days, 1)
        starts_at = store.utc_midnight(start.date())
        ends_at = starts_at + timedelta(days=days)
    else:
        if target["all_day"]:
            end = start + (extra["length"] or timedelta(hours=1))
        starts_at, ends_at = start, end
    try:
        changed, undo_entries = await store.change(conn, rows, occurrence, series, starts_at, ends_at, all_day)
    except store.FixedDay:
        return Outcome(f'I can only change the time of "{title}" here. Move its day in Google Calendar.')

    shown = {"event": changed, "start": start, "end": end}
    if all_day:
        shown.update(start=datetime.combine(start.date(), time(), now.tzinfo))
        shown.update(end=shown["start"] + (ends_at - starts_at))
    what = f'all of "{title}" to {_spoken_rule(changed["recurrence"][0])}, next' if series else f'"{title}" to'
    return Outcome(
        f"Moved {what} {_span(shown, now)}." + _clash(await store.list_events_db(conn), shown),
        _remember_undo(undo_entries),
    )


async def _remind(conn, conversation_id, message, rows, occurrence, master, series, now) -> Outcome:
    offset = int(_offset(_BEFORE.search(message)).total_seconds())
    title = occurrence["event"]["title"]
    try:
        reminder, due = await event_reminders.add(
            conn, rows, master["id"], occurrence["original"], offset, series, now.tzinfo.key, now
        )
    except event_reminders.Passed:
        return Outcome(f'That time has already passed for "{title}", so no reminder was set.')
    reminder_chat._last[conversation_id] = reminder["id"]  # "cancel it" means the reminder now.
    _last.pop(conversation_id, None)
    every = ", and before every one after that" if series else ""
    return Outcome(
        f'Reminder set for "{title}": {describe(due, now)}{every}.',
        reminder_chat._remember_undo(reminder["id"], None),
    )


def _offset(match: re.Match) -> timedelta:
    amount = (match["amount"] or match["late_amount"]).lower()
    if amount == "half an hour":
        return timedelta(minutes=30)
    number, unit = amount.rsplit(" ", 1)
    return _duration(number, unit)


async def _before_event(conn, conversation_id, message, now) -> Outcome | None:
    """"Remind me 10 minutes before the dentist". None if no event is meant."""
    match = _BEFORE.search(message)
    if not match:
        return None
    named = parse(match["name"] or match["late_name"], now)
    words = _words(named.rest) - {"every", "all", "each", "event", "next"}
    if not words:
        return None
    day = named.day
    if day is None and named.weekday is not None:
        day = now.date() + timedelta(days=(named.weekday - now.weekday()) % 7)
    unique = {}
    for occurrence in store.occurrences(await store.list_events_db(conn), now, now + timedelta(days=400)):
        event = occurrence["event"]
        if words <= _words(event["title"]) and (not day or occurrence["start"].date() == day) \
                and occurrence["start"] > now:
            unique.setdefault(event["series_id"] or event["id"], occurrence)
    matches = list(unique.values())
    if not matches:
        return None
    scope = "series" if re.search(r"\b(?:every|all|each)\b", message, re.I) else \
        "one" if re.search(r"\b(?:just|only|this|next)\b", message, re.I) else None
    if len(matches) > 1:
        _waiting[conversation_id] = {"kind": "which", "intent": "remind", "message": message, "matches": matches}
        listed = "\n".join(f"- {_named(o, now)}" for o in matches)
        return Outcome(f"Which one do you mean?\n{listed}")
    return await _apply(conn, conversation_id, "remind", message, matches[0], now, scope)


async def _answer(conn, conversation_id, message, waiting, now) -> Outcome | None:
    """Handle the reply to a question Jarvis asked. None means it wasn't an answer."""
    if _NEVER_MIND.search(message):
        return Outcome("Okay, I'll leave it.")
    kind = waiting["kind"]
    if kind == "title":
        return await _create(conn, conversation_id, f"{waiting['message']} {message}", None, now)
    if kind == "scope":
        scope = "series" if _SERIES.search(message) or re.search(r"\b(?:whole|every)\b", message, re.I) else \
            "one" if _SINGLE.search(message) else None
        if scope is None:
            return None
        return await _apply(conn, conversation_id, waiting["intent"], waiting["message"],
                            waiting["occurrence"], now, scope)
    if kind == "which":
        words = _words(message)
        said = parse(message, now)
        matches = [
            o for o in waiting["matches"]
            if words & _words(o["event"]["title"])
            or said.day == o["start"].date() or said.weekday == o["start"].weekday()
        ]
        if len(matches) != 1:
            return None
        return await _apply(conn, conversation_id, waiting["intent"], waiting["message"], matches[0], now)
    # A bare "6" or "6:30" is a time here.
    answer = re.sub(r"^\W*(?=\d{1,2}(?::\d{2})?\W*$)", "at ", message)
    when, extra = _event_when(answer, now, moving=kind == "new_time")
    if not (when.has_any or extra["end"] or extra["length"] or extra["all_day"]):
        return None
    if kind == "time":
        return await _create(conn, conversation_id, f"{waiting['message']} {answer}", None, now)
    return await _apply(conn, conversation_id, "move", f"move to {answer.removeprefix('to ')}",
                        waiting["occurrence"], now, waiting["scope"])
