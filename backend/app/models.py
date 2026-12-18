from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    conversation_id: UUID | None = None
    timezone: str | None = None


class ChatResponse(BaseModel):
    conversation_id: UUID
    assistant_message: str


class Message(BaseModel):
    id: UUID
    conversation_id: UUID
    role: Literal["user", "assistant", "system"]
    content: str
    created_at: datetime


class Conversation(BaseModel):
    id: UUID
    title: str | None = None
    created_at: datetime
    updated_at: datetime
    messages: list[Message]

class MemoryCreateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=2000)

class Memory(BaseModel):
    id: UUID
    content: str
    created_at: datetime

class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)

class PendingMemoryChanges(BaseModel):
    id : UUID
    action: Literal["REPLACE", "DELETE"]
    target_memory_id: UUID
    target_content: str
    proposed_content: str | None = None
    created_at: datetime

class Reminder(BaseModel):
    id: UUID
    content: str
    due_at: datetime
    repeat: str | None = None
    snoozed_until: datetime | None = None

class ReminderDismissRequest(BaseModel):
    due_at: datetime

class ReminderSnoozeRequest(BaseModel):
    seconds: int = Field(ge=1, le=604800)  # up to a week

class ReminderUpdateRequest(BaseModel):
    content: str = Field(min_length=1, max_length=500, pattern=r"\S")
    due_at: AwareDatetime | None = None  # None keeps the current time
    repeat: Literal["daily", "weekdays", "weekly", "monthly", "yearly"] | None = None
    timezone: str
