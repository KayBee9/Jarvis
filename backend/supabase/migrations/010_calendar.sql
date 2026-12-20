-- Calendar events. All-day events are stored as midnight UTC of their dates (end exclusive).
-- A row with series_id replaces (or, if cancelled, removes) one occurrence of that series.
-- dirty and deleted mark changes that the next Google sync still has to send.

create table if not exists calendar_events (
  id uuid primary key default gen_random_uuid(),
  title text not null,
  location text,
  starts_at timestamptz not null,
  ends_at timestamptz not null,
  all_day boolean not null default false,
  timezone text not null,
  recurrence text[] not null default '{}',
  series_id uuid references calendar_events (id) on delete cascade,
  original_start timestamptz,
  cancelled boolean not null default false,
  calendar_id text,
  google_id text unique,
  google_etag text,
  dirty boolean not null default true,
  deleted boolean not null default false,
  created_at timestamptz not null default now()
);

create table if not exists calendar_sync (
  calendar_id text primary key,
  sync_token text not null
);
