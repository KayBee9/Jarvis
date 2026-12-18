-- Reminders. due_at is the scheduled occurrence; a snooze never shifts the schedule.
-- anchor_at is the first scheduled time, so repeats don't drift (e.g. monthly on the 31st).

create table if not exists reminders (
  id uuid primary key default gen_random_uuid(),
  content text not null,
  due_at timestamptz not null,
  anchor_at timestamptz not null,
  repeat text check (repeat in ('daily', 'weekdays', 'weekly', 'monthly', 'yearly')),
  timezone text not null,
  snoozed_until timestamptz,
  completed_at timestamptz,
  created_at timestamptz not null default now()
);

create index if not exists reminders_pending_idx
  on reminders (due_at) where completed_at is null;
