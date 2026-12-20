-- A reminder that follows a calendar event. event_id has no foreign key on purpose: if the
-- event disappears the reminder is paused, so that undo can bring both back.

create table if not exists event_reminders (
  reminder_id uuid primary key references reminders (id) on delete cascade,
  event_id uuid not null,
  offset_seconds integer not null,
  every_occurrence boolean not null default false,
  occurrence timestamptz not null,
  synced_due timestamptz not null,
  synced_title text not null,
  suspended boolean not null default false
);
