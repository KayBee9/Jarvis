import asyncio
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app import calendar_api, calendar_chat, calendar_events, event_reminders, google_sync, main, reminder_chat, reminders
from app.models import CalendarEventRequest, CalendarEventUpdateRequest, ChatRequest, EventReminder

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 18, 14, 0, tzinfo=TZ)  # a Friday
CONVERSATION = uuid4()


def at(month, day, hour, minute=0, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


@pytest.fixture
def store(monkeypatch):
    rows, pending = {}, []

    async def listing(conn):
        return sorted((dict(r) for r in rows.values()), key=lambda r: r["starts_at"])

    async def save(conn, event):
        rows[event["id"]] = dict(event)

    async def delete(conn, event_id):
        rows.pop(event_id, None)
        for key in [k for k, r in rows.items() if r["series_id"] == event_id]:
            del rows[key]

    async def reminder_listing(conn):
        return [dict(r) for r in pending]

    monkeypatch.setattr(calendar_events, "list_events_db", listing)
    monkeypatch.setattr(calendar_events, "save_event_db", save)
    monkeypatch.setattr(calendar_events, "delete_event_db", delete)
    monkeypatch.setattr(reminders, "list_reminders_db", reminder_listing)
    links = {}

    async def create_reminder(conn, content, due_at, repeat, timezone_name):
        row = dict(id=uuid4(), content=content, due_at=due_at, anchor_at=due_at, repeat=repeat,
                   timezone=timezone_name, snoozed_until=None, completed_at=None)
        pending.append(row)
        return dict(row)

    async def get_reminder(conn, reminder_id):
        return next((dict(r) for r in pending if r["id"] == reminder_id), None)

    async def update_reminder(conn, reminder):
        pending[[r["id"] for r in pending].index(reminder["id"])] = dict(reminder)

    async def delete_reminder(conn, reminder_id):
        pending[:] = [r for r in pending if r["id"] != reminder_id]
        links.pop(reminder_id, None)

    async def list_links(conn):
        return [dict(link) for link in links.values()]

    async def save_link(conn, link):
        links[link["reminder_id"]] = dict(link)

    monkeypatch.setattr(reminders, "create_reminder_db", create_reminder)
    monkeypatch.setattr(reminders, "get_reminder_db", get_reminder)
    monkeypatch.setattr(reminders, "update_reminder_db", update_reminder)
    monkeypatch.setattr(reminders, "delete_reminder_db", delete_reminder)
    monkeypatch.setattr(event_reminders, "list_links_db", list_links)
    monkeypatch.setattr(event_reminders, "save_link_db", save_link)
    for state in (calendar_chat._waiting, calendar_chat._last, calendar_chat._undo,
                  reminder_chat._waiting, reminder_chat._last):
        state.clear()
    rows_and_reminders = type("Store", (), {"rows": rows, "reminders": pending})
    return rows_and_reminders


def say(message):
    return asyncio.run(
        calendar_chat.handle_message(None, CONVERSATION, message, "Europe/Berlin", now=NOW)
    )


def undo(outcome):
    assert asyncio.run(calendar_chat.undo(None, outcome.undo_token))


def only(store):
    (row,) = store.rows.values()
    return row


def times(store, days=60):
    found = calendar_events.occurrences(list(store.rows.values()), NOW, NOW + timedelta(days=days))
    return [o["start"] for o in found]


@pytest.mark.parametrize(
    "message, title, start, end",
    [
        ("add dentist next tuesday 3 to 4pm", "dentist", at(12, 22, 15), at(12, 22, 16)),
        ("add dentist tomorrow at 3", "dentist", at(12, 19, 15), at(12, 19, 16)),
        ("Add lunch tomorrow at 3.30.", "lunch", at(12, 19, 15, 30), at(12, 19, 16, 30)),
        ("add a meeting tomorrow 9 to 10", "meeting", at(12, 19, 9), at(12, 19, 10)),
        ("schedule a meeting with Bob on monday from 11 to 1pm", "meeting with Bob", at(12, 21, 11), at(12, 21, 13)),
        ("put lunch in my calendar tomorrow 12:00-12:45", "lunch", at(12, 19, 12), at(12, 19, 12, 45)),
        ("book gym tomorrow at 6 for 90 minutes", "gym", at(12, 19, 18), at(12, 19, 19, 30)),
    ],
)
def test_create_timed(store, message, title, start, end):
    say(message)
    row = only(store)
    assert (row["title"], row["starts_at"], row["ends_at"], row["all_day"]) == (title, start, end, False)


def test_create_with_location(store):
    say("add dentist tomorrow at 3 at Main Street clinic")
    assert (only(store)["title"], only(store)["location"]) == ("dentist", "Main Street clinic")


@pytest.mark.parametrize(
    "message, first, last",
    [
        ("add holiday on May 1", date(2027, 5, 1), date(2027, 5, 1)),
        ("add vacation from May 1 to May 5 to my calendar", date(2027, 5, 1), date(2027, 5, 5)),
    ],
)
def test_create_all_day(store, message, first, last):
    say(message)
    row = only(store)
    assert row["all_day"]
    assert (row["starts_at"].date(), row["ends_at"].date()) == (first, last + timedelta(days=1))


@pytest.mark.parametrize(
    "message, expected",
    [
        ("add review every other friday at 10", [at(12, 25, 10), at(1, 8, 10, year=2027)]),
        ("add review every second friday of the month at 10", [at(1, 8, 10, year=2027), at(2, 12, 10, year=2027)]),
        ("add gym every monday and wednesday at 7am", [at(12, 21, 7), at(12, 23, 7)]),
        ("add standup every weekday at 9am", [at(12, 21, 9), at(12, 22, 9)]),
    ],
)
def test_repeats(store, message, expected):
    say(message)
    assert times(store)[:2] == expected


def test_repeat_keeps_clock_time_across_daylight_saving(store):
    say("add standup every week on monday at 9am")
    assert {t.hour for t in times(store, days=150)} == {9}


def test_missing_time_is_asked_for(store):
    assert "When is" in say("add an appointment called dentist").reply
    say("tomorrow at 3")
    assert only(store)["starts_at"] == at(12, 19, 15)


def test_overlap_is_created_with_a_warning(store):
    say("add gym tomorrow at 3")
    assert "overlaps with gym" in say("add dentist tomorrow at 3:30pm").reply
    assert len(store.rows) == 2


def test_cancel_one_occurrence_then_undo(store):
    say("add gym every monday at 7am")
    assert "whole series" in say("cancel gym").reply
    outcome = say("just this one")
    assert times(store)[0] == at(12, 28, 7)
    undo(outcome)
    assert times(store)[0] == at(12, 21, 7)


def test_move_series_and_one_occurrence(store):
    say("add gym every monday at 7am")
    say("move just this gym to 8am")
    assert times(store)[:2] == [at(12, 21, 8), at(12, 28, 7)]
    say("move the whole gym series to tuesday at 9am")
    assert times(store)[:2] == [at(12, 22, 9), at(12, 29, 9)]


@pytest.mark.parametrize("command", ["cancel just this gym", "move just this gym to 8am"])
def test_undo_of_one_day_survives_a_sync(store, command):
    say("add gym every monday at 7am")
    only(store).update(google_id="abc", dirty=False)
    undo(say(command))
    assert times(store)[:2] == [at(12, 21, 7), at(12, 28, 7)]


def test_undo_of_a_cancelled_series_keeps_one_off_changes(store):
    say("add gym every monday at 7am")
    say("move just this gym to 8am")
    undo(say("cancel the whole gym series"))
    assert times(store)[:2] == [at(12, 21, 8), at(12, 28, 7)]


def test_a_shared_word_is_not_enough_to_cancel(store):
    say("add call with Sam tomorrow at 3")
    assert say("cancel my subscription with Netflix") is None
    assert len(store.rows) == 1


def test_it_means_the_reminder_after_a_reminder_request(store):
    say("add dentist tomorrow at 3")
    assert say("remind me at 5 to stretch") is None
    assert say("cancel it") is None


def test_move_keeps_length(store):
    say("add dentist tomorrow 3 to 3:30pm")
    say("move dentist to monday at 5")
    assert (only(store)["starts_at"], only(store)["ends_at"]) == (at(12, 21, 17), at(12, 21, 17, 30))


def test_cancel_marks_synced_events_for_google(store):
    say("add dentist tomorrow at 3")
    only(store).update(google_id="abc", dirty=False)
    outcome = say("cancel the dentist")
    assert only(store)["deleted"] and only(store)["dirty"] and times(store) == []
    undo(outcome)
    assert not only(store)["deleted"] and times(store) == [at(12, 19, 15)]


def test_what_do_i_have_lists_events_and_reminders(store):
    store.reminders.append(dict(id=uuid4(), content="call Mom", due_at=at(12, 19, 10), repeat=None,
                                anchor_at=at(12, 19, 10), snoozed_until=None, timezone="Europe/Berlin"))
    say("add dentist tomorrow at 3")
    reply = say("what do I have tomorrow?").reply
    assert reply.index("call Mom") < reply.index("dentist")
    assert "call Mom" not in say("what events do I have tomorrow?").reply


@pytest.mark.parametrize(
    "message",
    ["remind me tomorrow at 3 to call Mom", "cancel that", "change the subject", "add this to your memory today",
     "How are you today?"],
)
def test_other_messages_are_left_alone(store, fake_llm, message):
    assert say(message) is None
    assert store.rows == {}


def test_sync_without_settings_says_so(store):
    assert "isn't set up" in say("sync my calendar").reply


class Call:
    def __init__(self, result):
        self.result, self.headers = result, {}

    def execute(self):
        return self.result


class FakeGoogle:
    def __init__(self):
        self.remote, self.inserted, self.patched = [], [], []

    def events(self):
        return self

    def list(self, **options):
        return Call({"items": self.remote, "nextSyncToken": "next"})

    def insert(self, calendarId, body):
        self.inserted.append(body)
        return Call({"id": body["id"], "etag": "1"})

    def patch(self, calendarId, eventId, body):
        self.patched.append(body)
        return Call({"id": eventId, "etag": "3"})


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()

    async def get_token(conn, calendar_id):
        return None

    async def set_token(conn, calendar_id, token):
        pass

    monkeypatch.setattr(google_sync, "_service", lambda: fake)
    monkeypatch.setattr(google_sync, "_get_token_db", get_token)
    monkeypatch.setattr(google_sync, "_set_token_db", set_token)
    return fake


def test_sync_sends_new_events_once(store, google):
    say("add dentist tomorrow at 3")
    assert "1 sent" in say("sync my calendar").reply
    assert google.inserted[0]["summary"] == "dentist"
    assert "0 sent" in say("sync my calendar").reply


def test_sync_lets_google_win(store, google):
    say("add dentist tomorrow at 3")
    say("sync my calendar")
    say("move dentist to 5")
    google.remote = [{"id": only(store)["google_id"], "etag": "2", "status": "confirmed", "summary": "Dentist (moved)",
                      "start": {"dateTime": "2026-12-20T10:00:00+01:00", "timeZone": "Europe/Berlin"},
                      "end": {"dateTime": "2026-12-20T11:00:00+01:00"}}]
    say("sync my calendar")
    assert (only(store)["title"], only(store)["starts_at"]) == ("Dentist (moved)", at(12, 20, 10))
    assert google.patched == []


def test_sync_reads_a_series_with_a_removed_occurrence(store, google):
    start = {"dateTime": "2026-12-21T07:00:00+01:00", "timeZone": "Europe/Berlin"}
    google.remote = [
        {"id": "gym_1", "etag": "a", "status": "cancelled", "recurringEventId": "gym",
         "originalStartTime": start},
        {"id": "gym", "etag": "b", "summary": "gym", "start": start,
         "end": {"dateTime": "2026-12-21T08:00:00+01:00"}, "recurrence": ["RRULE:FREQ=WEEKLY;BYDAY=MO"]},
    ]
    say("sync my calendar")
    assert times(store)[0] == at(12, 28, 7)
    google.remote = [{"id": "gym", "status": "cancelled"}]
    say("sync my calendar")
    assert store.rows == {}


def test_undo_bar_is_labelled_for_the_calendar(store, fake_db):
    async def scenario():
        response = await main.chat(ChatRequest(message="add dentist tomorrow at 3"), conn=fake_db.conn)
        async for _ in response.body_iterator:
            pass
        return response

    assert asyncio.run(scenario()).headers["x-undo-label"] == "Calendar updated"


def ringing(store):
    """When each live reminder will ring."""
    return [r["due_at"] for r in store.reminders if not r["completed_at"]]


def refresh():
    asyncio.run(event_reminders.refresh(None, NOW))


@pytest.mark.parametrize("message", [
    "remind me 10 minutes before the dentist", "remind me about the dentist 10 minutes before",
])
def test_reminder_before_an_event_follows_it(store, message):
    say("add dentist next tuesday at 3")
    reply = say(message).reply
    assert reply.startswith('Reminder set for "dentist"') and ringing(store) == [at(12, 22, 14, 50)]
    say("move dentist to wednesday at 5")
    assert ringing(store) == [at(12, 23, 16, 50)]
    cancelled = say("cancel dentist")
    assert ringing(store) == []
    undo(cancelled)
    assert ringing(store) == [at(12, 23, 16, 50)]


def test_a_reminder_the_user_cancelled_stays_cancelled(store):
    say("add dentist next tuesday at 3")
    say("remind me an hour before the dentist")
    store.reminders[0]["completed_at"] = NOW
    say("move dentist to wednesday at 5")
    assert ringing(store) == []


def test_other_reminder_requests_are_passed_on(store):
    say("add dentist next tuesday at 3")
    assert say("remind me 10 minutes before the meeting to call Mom") is None
    assert say("remind me at 5 to stretch") is None
    assert store.reminders == []


def test_repeating_event_asks_one_or_every(store):
    say("add gym every monday at 7am")
    assert "or every one" in say("remind me 30 minutes before gym").reply
    say("every one")
    assert ringing(store) == [at(12, 21, 6, 30)]
    say("cancel just this gym")
    refresh()
    assert ringing(store) == [at(12, 28, 6, 30)]


def test_done_moves_an_every_occurrence_reminder_on(store, monkeypatch):
    say("add gym every monday at 7am")
    say("remind me 30 minutes before every gym")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(event_reminders, "datetime", Clock)
    assert asyncio.run(event_reminders.advance(None, dict(store.reminders[0])))
    assert ringing(store) == [at(12, 28, 6, 30)]


def listed(days=40):
    start = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return asyncio.run(calendar_api.list_occurrences(start, start + timedelta(days=days), "Europe/Berlin", conn=True))


def request(**changes):
    start = (datetime.now(TZ) + timedelta(days=2)).replace(hour=15, minute=0, second=0, microsecond=0)
    fields = dict(title="dentist", start=start, end=start + timedelta(hours=1), timezone="Europe/Berlin", repeat="")
    return {**fields, **changes}


def as_update(item, **changes):
    fields = dict(title=item["title"], start=item["start"], end=item["end"], original=item["original"],
                  timezone="Europe/Berlin", repeat=item["repeat"] if item["repeat"] != "custom" else None)
    return CalendarEventUpdateRequest(**{**fields, **changes})


def test_panel_add_edit_delete_with_reminder(store):
    reminder = EventReminder(seconds=600)
    asyncio.run(calendar_api.create_event(CalendarEventRequest(**request(reminder=reminder)), conn=True))
    (item,) = listed()
    assert item["reminder"] == {"seconds": 600, "every": False}
    later = item["start"] + timedelta(hours=2)
    asyncio.run(calendar_api.update_event(item["id"], as_update(item, start=later, end=later + timedelta(hours=1)), conn=True))
    (moved,) = listed()
    assert moved["start"] == later and ringing(store) == [later - timedelta(minutes=10)]
    asyncio.run(calendar_api.delete_event(moved["id"], moved["original"], "one", conn=True))
    assert listed() == [] and ringing(store) == []


def test_panel_edits_one_occurrence_or_the_series(store):
    asyncio.run(calendar_api.create_event(CalendarEventRequest(**request(repeat="weekly")), conn=True))
    first, second = listed()[:2]
    asyncio.run(calendar_api.update_event(first["id"], as_update(first, title="checkup"), conn=True))
    assert [o["title"] for o in listed()[:2]] == ["checkup", "dentist"]
    asyncio.run(calendar_api.update_event(second["id"], as_update(second, title="cleaning", scope="series"), conn=True))
    assert {o["title"] for o in listed()} == {"cleaning"}
    third = listed()[2]
    asyncio.run(calendar_api.delete_event(third["id"], third["original"], "series", conn=True))
    assert listed() == []


def test_panel_rejects_a_reminder_that_has_passed_without_saving(store):
    payload = CalendarEventRequest(**request(reminder=EventReminder(seconds=10 * 86400 // 4)))
    with pytest.raises(calendar_api.HTTPException):
        asyncio.run(calendar_api.create_event(payload, conn=True))
    assert store.rows == {}
