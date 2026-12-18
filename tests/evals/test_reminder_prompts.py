import asyncio

import pytest

from app import agent, reminder_chat

pytestmark = pytest.mark.eval


@pytest.fixture(autouse=True)
def real_llm(monkeypatch):
    monkeypatch.setattr(agent, "_memory_provider", None)


# Only phrasings that the code doesn't recognise by itself ever reach the model.
@pytest.mark.parametrize(
    "message, intent",
    [
        ("I need a reminder to buy milk at 5pm", "create"),
        ("Don't let me forget the oven, remind me in 20 minutes", "create"),
        ("Got any reminders for me?", "list"),
        ("I don't need the dentist reminder anymore", "cancel"),
        ("Can the dentist reminder be at 4 instead?", "move"),
        ("That song reminds me of summer", "none"),
        ("How do reminders work?", "none"),
    ],
)
def test_reminder_intent(message, intent):
    assert asyncio.run(reminder_chat.classify(message))[0] == intent
