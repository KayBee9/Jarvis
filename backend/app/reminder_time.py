"""Date and time understanding for reminders. Plain code on purpose: small local
models get date arithmetic wrong, so the LLM never calculates a time."""
import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]
_NUMBERS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty five": 45, "fifty": 50,
    "sixty": 60, "ninety": 90,
}
# Default clock time for "tomorrow morning", "tonight", ...
_PERIODS = {"morning": 9, "afternoon": 15, "evening": 18, "night": 20}

_NUM = r"(?:\d+|" + "|".join(sorted(_NUMBERS, key=len, reverse=True)) + r")"
_UNIT = r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?)"
_DAY = "|".join(WEEKDAYS)
_MONTH = "|".join(MONTHS)


@dataclass
class When:
    """What a message says about time. `rest` is the message with those words removed."""
    rest: str = ""
    delta: timedelta | None = None       # "in 2 hours"
    shift: timedelta | None = None       # "by an hour", relative to an existing reminder
    day: date | None = None
    weekday: int | None = None
    hour: int | None = None
    minute: int = 0
    meridiem: str | None = None          # "am" / "pm"; None means not said
    period: str | None = None            # "morning", "evening", ...
    repeat: str | None = None
    unsupported: bool = False            # a repeat pattern we can't schedule

    @property
    def has_time(self) -> bool:
        return self.delta is not None or self.hour is not None or self.period is not None

    @property
    def has_any(self) -> bool:
        return self.has_time or bool(self.day or self.repeat or self.shift) or self.weekday is not None


def _number(word: str) -> int:
    return int(word) if word.isdigit() else _NUMBERS[word.lower()]


def _duration(amount: str, unit: str) -> timedelta:
    n = _number(amount)
    unit = unit.lower()
    if unit.startswith("s"):
        return timedelta(seconds=n)
    if unit.startswith("mi"):
        return timedelta(minutes=n)
    if unit.startswith("h"):
        return timedelta(hours=n)
    if unit.startswith("w"):
        return timedelta(weeks=n)
    if unit.startswith("mo"):
        return timedelta(days=30 * n)
    return timedelta(days=n)


def _add_months(start: date, months: int) -> date:
    year, month = divmod(start.month - 1 + months, 12)
    year, month = start.year + year, month + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


def _calendar_day(today: date, day: int, month: int | None) -> date | None:
    """The next date matching a day of the month, optionally in a given month."""
    for offset in range(0, 49):
        first = _add_months(today.replace(day=1), offset)
        if month and first.month != month:
            continue
        try:
            candidate = first.replace(day=day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate
    return None


def parse(text: str, now: datetime, moving: bool = False) -> When:
    """Pull time expressions out of `text`. With `moving`, "to 7" and "by an hour" count too."""
    found = When()
    rest = re.sub(r"\b([ap])\.\s?m\.?", r"\1m", text, flags=re.I)
    today = now.date()

    def take(pattern: str) -> re.Match | None:
        nonlocal rest
        match = re.search(pattern, rest, flags=re.I)
        if match:
            rest = rest[: match.start()] + " " + rest[match.end():]
        return match

    # Repeats. Patterns we can't schedule are flagged instead of silently simplified.
    if take(rf"\bevery (?:other|second|\d+|two|three) \w+|\bevery (?:{_DAY})s?(?:,| and) (?:{_DAY})s?\b"
            r"|\bevery (?:hour|minute|weekend)\b|\bhourly\b|\bfortnightly\b"):
        found.unsupported = True
    elif take(r"\bevery weekday\b|\b(?:on )?weekdays\b"):
        found.repeat = "weekdays"
    elif m := take(rf"\bevery ({_DAY})\b|\b(?:on )?({_DAY})s\b"):
        found.repeat = "weekly"
        found.weekday = WEEKDAYS.index((m[1] or m[2]).lower())
    elif m := take(r"\bevery (morning|afternoon|evening|night)\b"):
        found.repeat, found.period = "daily", m[1].lower()
    elif take(r"\bevery ?day\b|\bdaily\b"):
        found.repeat = "daily"
    elif take(r"\bevery week\b|\bweekly\b"):
        found.repeat = "weekly"
    elif take(r"\bevery month\b|\bmonthly\b"):
        found.repeat = "monthly"
    elif take(r"\bevery year\b|\byearly\b|\bannually\b"):
        found.repeat = "yearly"

    # Durations
    span = rf"({_NUM}) ({_UNIT})(?:(?: and)? ({_NUM}) ({_UNIT}))?"
    if take(r"\bin half an hour\b"):
        found.delta = timedelta(minutes=30)
    elif take(r"\bin half a minute\b"):
        found.delta = timedelta(seconds=30)
    elif m := take(rf"\b(?:in|after) {span}\b(?: from now\b)?|\b{span} from now\b"):
        first = 1 if m[1] else 5
        found.delta = _duration(m[first], m[first + 1])
        if m[first + 2]:
            found.delta += _duration(m[first + 2], m[first + 3])
    elif moving and (m := take(rf"\b(?:by |for |back (?:by )?)?({_NUM}) ({_UNIT})\b(?: (later|earlier)\b)?")):
        found.shift = _duration(m[1], m[2])
        if (m[3] or "").lower() == "earlier":
            found.shift = -found.shift

    # Dates
    if take(r"\b(?:the )?day after tomorrow\b"):
        found.day = today + timedelta(days=2)
    elif m := take(r"\btomorrow\b(?: (morning|afternoon|evening|night))?"):
        found.day = today + timedelta(days=1)
        found.period = m[1].lower() if m[1] else found.period
    elif take(r"\btonight\b"):
        found.day, found.period = today, "night"
    elif m := take(r"\bthis (morning|afternoon|evening)\b"):
        found.day, found.period = today, m[1].lower()
    elif take(r"\btoday\b"):
        found.day = today
    elif m := take(r"\b(?:on )?(\d{4}-\d{2}-\d{2})\b"):
        try:
            found.day = date.fromisoformat(m[1])
        except ValueError:
            found.unsupported = True
    elif m := take(rf"\b(?:on )?({_MONTH}) (\d{{1,2}})(?:st|nd|rd|th)?\b"):
        found.day = _calendar_day(today, int(m[2]), MONTHS.index(m[1].lower()) + 1)
    elif m := take(rf"\b(?:on )?(?:the )?(\d{{1,2}})(?:st|nd|rd|th)? (?:of )?({_MONTH})\b"):
        found.day = _calendar_day(today, int(m[1]), MONTHS.index(m[2].lower()) + 1)
    elif m := take(r"\bon the (\d{1,2})(?:st|nd|rd|th)\b"):
        found.day = _calendar_day(today, int(m[1]), None)
    elif found.weekday is None and (m := take(rf"\b(?:(?:on|next|this|to) )?({_DAY})\b")):
        found.weekday = WEEKDAYS.index(m[1].lower())

    if found.period is None and (m := take(r"\b(?:in the |at )(morning|afternoon|evening|night)\b")):
        found.period = m[1].lower()

    # Clock times
    lead = r"(?:at|to|by|until)" if moving else r"(?:at)"
    if take(r"\b(?:at |to )?noon\b"):
        found.hour, found.meridiem = 12, "pm"
    elif take(r"\b(?:at |to )?midnight\b"):
        found.hour, found.meridiem = 12, "am"
    elif m := take(
        rf"\b(?:{lead} )?(\d{{1,2}})(?::(\d{{2}}))? ?(am|pm)\b"
        rf"|\b(?:{lead} )?(\d{{1,2}}):(\d{{2}})\b"
        rf"|\b{lead} (\d{{1,2}}|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b(?: o'?clock)?"
    ):
        hour = _number(m[1] or m[4] or m[6])
        minute = int(m[2] or m[5] or 0)
        if hour <= 23 and minute <= 59 and not (m[3] and not 1 <= hour <= 12):
            found.hour, found.minute = hour, minute
            found.meridiem = m[3].lower() if m[3] else None

    found.rest = " ".join(rest.split())
    return found


def _clock(when: When, day: date, now: datetime, previous: datetime | None) -> time:
    hour = when.hour
    if hour is None:
        if when.period:
            return time(_PERIODS[when.period])
        return previous.time() if previous else time(9)
    if when.meridiem:
        hour = hour % 12 + (12 if when.meridiem == "pm" else 0)
    elif 1 <= hour <= 12:
        # "at 6" with no am/pm: use the hints we have.
        if when.period:
            hour = hour % 12 + (0 if when.period == "morning" else 12)
        elif previous:
            hour = hour % 12 + (12 if previous.hour >= 12 else 0)
        elif day == now.date() and not when.repeat:
            upcoming = [h for h in (hour % 12, hour % 12 + 12) if time(h, when.minute) > now.time()]
            hour = upcoming[0] if upcoming else hour % 12
        else:
            hour = hour + 12 if hour <= 6 else hour
    return time(hour, when.minute)


def resolve(when: When, now: datetime, previous: datetime | None = None) -> datetime | None:
    """Turn parsed words into a moment in `now`'s timezone, or None if a time is missing.
    `previous` is the current time of a reminder being moved."""
    tz = now.tzinfo
    if previous:
        previous = previous.astimezone(tz)
        if when.shift:
            return previous + when.shift

    if when.delta is not None:
        # Add in UTC so a daylight-saving change doesn't stretch "in 2 hours".
        due = (now.astimezone(timezone.utc) + when.delta).astimezone(tz)
        if when.delta >= timedelta(days=1) and when.hour is not None:
            due = datetime.combine(due.date(), _clock(when, due.date(), now, previous), tz)
        return due

    if not when.has_any:
        return None
    if previous is None and when.hour is None and when.period is None:
        return None

    day = when.day
    if day is None and when.weekday is not None:
        day = now.date() + timedelta(days=(when.weekday - now.weekday()) % 7)
    explicit_day = when.day is not None
    if day is None:
        day = previous.date() if previous else now.date()

    due = datetime.combine(day, _clock(when, day, now, previous), tz)
    if due <= now and not explicit_day:
        due = datetime.combine(
            day + timedelta(days=7 if when.weekday is not None else 1), due.time(), tz
        )
    if when.repeat == "weekdays":
        while due.weekday() >= 5:
            due = datetime.combine(due.date() + timedelta(days=1), due.time(), tz)
    return due


def next_occurrence(anchor: datetime, repeat: str, after: datetime) -> datetime:
    """First occurrence of a repeating reminder later than `after`, at the anchor's clock time."""
    step = 0
    while True:
        if repeat in ("monthly", "yearly"):
            day = _add_months(anchor.date(), step * (12 if repeat == "yearly" else 1))
        else:
            day = anchor.date() + timedelta(days=step * (7 if repeat == "weekly" else 1))
        candidate = datetime.combine(day, anchor.time(), anchor.tzinfo)
        if candidate > after and not (repeat == "weekdays" and day.weekday() >= 5):
            return candidate
        step += 1


def describe(due: datetime, now: datetime, repeat: str | None = None) -> str:
    due = due.astimezone(now.tzinfo)
    # Seconds only matter for something that is about to happen.
    exact = timedelta(0) < due - now < timedelta(minutes=5)
    clock = due.strftime("%I:%M:%S %p" if exact else "%I:%M %p").lstrip("0")
    days = (due.date() - now.date()).days
    if days == 0:
        day = "today"
    elif days == 1:
        day = "tomorrow"
    else:
        day = f"{due:%A, %B} {due.day}" + (f", {due.year}" if due.year != now.year else "")
    text = f"{day} at {clock}"
    if repeat:
        every = {
            "daily": "every day", "weekdays": "every weekday", "weekly": f"every {due:%A}",
            "monthly": "every month", "yearly": "every year",
        }[repeat]
        text = f"{every} at {clock}, starting {day}"
    return text
