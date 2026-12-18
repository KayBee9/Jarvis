import asyncio
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app import main, reminder_chat, reminders
from app.models import ChatRequest
from app.reminder_time import next_occurrence, parse, resolve

TZ = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 12, 18, 14, 0, tzinfo=TZ)  # a Friday


def at(month, day, hour, minute=0, year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


@pytest.mark.parametrize(
    "message, expected",
    [
        ("in 20 minutes", at(12, 18, 14, 20)),
        ("in two hours", at(12, 18, 16)),
        ("at 6", at(12, 18, 18)),
        ("at 9am", at(12, 19, 9)),
        ("tomorrow at 6", at(12, 19, 18)),
        ("tomorrow morning", at(12, 19, 9)),
        ("tonight at 9", at(12, 18, 21)),
        ("on monday at 10:30", at(12, 21, 10, 30)),
        ("next friday at 9 a.m.", at(12, 25, 9)),
        ("on January 5th at noon", at(1, 5, 12, year=2027)),
        ("every weekday at 8", at(12, 21, 8)),
    ],
)
def test_time_phrases(message, expected):
    assert resolve(parse(message, NOW), NOW) == expected


@pytest.mark.parametrize("message", ["call Mom", "call Mom tomorrow"])
def test_missing_time_is_not_guessed(message):
    assert resolve(parse(message, NOW), NOW) is None


def test_monthly_repeat_does_not_drift_after_a_short_month():
    anchor = at(1, 31, 9)
    assert next_occurrence(anchor, "monthly", anchor) == at(2, 28, 9)
    assert next_occurrence(anchor, "monthly", at(2, 28, 9)) == at(3, 31, 9)


@pytest.fixture
def store(monkeypatch):
    rows = {}

    async def create(conn, content, due_at, repeat, timezone_name):
        row = dict(id=uuid4(), content=content, due_at=due_at, anchor_at=due_at, repeat=repeat,
                   timezone=timezone_name, snoozed_until=None, completed_at=None)
        rows[row["id"]] = row
        return dict(row)

    async def listing(conn):
        return [dict(r) for r in rows.values() if not r["completed_at"]]

    async def update(conn, reminder):
        rows[reminder["id"]] = dict(reminder)

    async def delete(conn, reminder_id):
        del rows[reminder_id]

    monkeypatch.setattr(reminders, "create_reminder_db", create)
    monkeypatch.setattr(reminders, "list_reminders_db", listing)
    monkeypatch.setattr(reminders, "update_reminder_db", update)
    monkeypatch.setattr(reminders, "delete_reminder_db", delete)
    for state in (reminder_chat._waiting, reminder_chat._last, reminder_chat._undo):
        state.clear()
    return rows


CONVERSATION = uuid4()


def say(message):
    return asyncio.run(
        reminder_chat.handle_message(None, CONVERSATION, message, "Europe/Berlin", now=NOW)
    )


def only(store):
    (row,) = store.values()
    return row


def test_create_then_undo(store, fake_llm):
    outcome = say("Hey Jarvis, remind me to call Mom at 6")
    assert only(store)["content"] == "call Mom"
    assert only(store)["due_at"] == at(12, 18, 18)
    assert "today at 6:00 PM" in outcome.reply
    assert fake_llm.calls == []  # common phrasing needs no model

    assert asyncio.run(reminder_chat.undo(None, outcome.undo_token))
    assert store == {}


def test_missing_time_is_asked_for(store, fake_llm):
    assert say("remind me to water the plants").reply.startswith("When")
    assert store == {}
    say("7pm")
    assert only(store)["content"] == "water the plants"
    assert only(store)["due_at"] == at(12, 18, 19)


def test_move_then_cancel(store, fake_llm):
    say("remind me to call Mom at 6pm")
    say("push it to 7")
    assert only(store)["due_at"] == at(12, 18, 19)
    say("push it back by an hour")
    assert only(store)["due_at"] == at(12, 18, 20)
    say("cancel the Mom reminder")
    assert only(store)["completed_at"]


def test_ambiguous_cancel_asks_which(store, fake_llm):
    say("remind me to call Mom at 6pm")
    say("remind me to call Dad at 7pm")
    assert say("cancel the call reminder").reply.startswith("Which")
    say("the Dad one")
    assert [r["content"] for r in store.values() if r["completed_at"]] == ["call Dad"]


def test_list_includes_repeats_on_the_asked_day(store, fake_llm):
    say("remind me every day at 8pm to stretch")
    say("remind me to call Mom at 6pm")
    reply = say("what do I have tomorrow?").reply
    assert "stretch" in reply and "call Mom" not in reply


def test_snooze_keeps_the_schedule(store, fake_llm):
    say("remind me every day at 8pm to stretch")
    say("snooze it for 30 minutes")
    assert only(store)["snoozed_until"] == at(12, 18, 14, 30)
    assert only(store)["due_at"] == at(12, 18, 20)


def test_unusual_phrasing_goes_to_the_model(store, fake_llm):
    fake_llm.reply = '{"intent": "create", "subject": "buy milk"}'
    say("I need a reminder at 5pm, buy milk")
    assert only(store)["content"] == "buy milk"


@pytest.mark.parametrize("message", ["That reminds me of Paris", "How are you today?"])
def test_ordinary_chat_is_left_alone(store, fake_llm, message):
    fake_llm.reply = '{"intent": "none", "subject": ""}'
    assert say(message) is None
    assert store == {}


def test_chat_replies_with_the_confirmation_and_saves_it(store, fake_llm, fake_db):
    async def scenario():
        response = await main.chat(ChatRequest(message="remind me in 5 minutes to stand up"), conn=fake_db.conn)
        return response, "".join([t async for t in response.body_iterator])

    response, reply = asyncio.run(scenario())
    assert reply.startswith('Reminder set: "stand up"')
    assert response.headers["x-reminder-undo"]
    assert fake_db.saved[-1] == ("assistant", reply)
    assert fake_llm.calls == []


def test_list_shows_a_snooze_without_changing_the_repeat_time(store, fake_llm):
    say("remind me every day at 8pm to stretch")
    say("snooze it for 30 minutes")
    reply = say("what are my reminders?").reply
    assert "every day at 8:00 PM" in reply and "snoozed until today at 2:30 PM" in reply


@pytest.mark.parametrize(
    "message, seconds",
    [
        ("in 30 seconds", 30),
        ("in 90 secs", 90),
        ("in a minute and 30 seconds", 90),
        ("in 2 minutes 15 seconds", 135),
        ("45 seconds from now", 45),
        ("in half a minute", 30),
    ],
)
def test_seconds(message, seconds):
    assert (resolve(parse(message, NOW), NOW) - NOW).total_seconds() == seconds


def test_reminder_in_seconds_is_registered_and_snoozable(store, fake_llm):
    assert "2:00:30 PM" in say("remind me in 30 seconds to check the oven").reply
    assert only(store)["content"] == "check the oven"
    say("snooze it for 45 seconds")
    assert (only(store)["snoozed_until"] - NOW).total_seconds() == 45


@pytest.mark.parametrize("repeat, kept", [(None, False), ("daily", True)])
def test_done_deletes_only_one_time_reminders(store, repeat, kept):
    async def scenario():
        row = await reminders.create_reminder_db(None, "x", at(12, 1, 9), repeat, "Europe/Berlin")
        await reminders.dismiss_reminder(None, row)

    asyncio.run(scenario())
    assert bool(store) is kept
