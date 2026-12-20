"use client";

import { useState } from "react";
import TimeField from "./TimeField";

type EventReminder = { seconds: number; every: boolean };

// One occurrence, as returned by GET /api/calendar/occurrences
type Occurrence = {
  id: string;
  title: string;
  location: string | null;
  all_day: boolean;
  original: string;
  repeats: boolean;
  repeat: string;
  reminder: EventReminder | null;
  start?: string; // timed events
  end?: string;
  start_date?: string; // all-day events; end_date is the last day
  end_date?: string;
};

// The edit form's state. `event` is null for a new one.
type Draft = {
  event: Occurrence | null;
  title: string;
  location: string;
  allDay: boolean;
  start: string; // datetime-local value, or a date when all day
  end: string;
  repeat: string;
  remind: string; // "", a number of seconds, or "custom"
  amount: string;
  unit: number;
  every: boolean;
  initialReminder: string; // to tell whether the reminder was touched
  asking: "save" | "delete" | null; // waiting for "this one or all?"
  error: string | null;
};

const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

const REPEATS = [
  ["", "Does not repeat"],
  ["daily", "Every day"],
  ["weekdays", "Every weekday"],
  ["weekly", "Every week"],
  ["monthly", "Every month"],
  ["yearly", "Every year"],
];

const REMINDERS = [
  ["", "No reminder"],
  ["0", "At the start"],
  ["600", "10 minutes before"],
  ["3600", "1 hour before"],
  ["86400", "1 day before"],
  ["custom", "Other…"],
];

const fieldClass = "mt-1 w-full rounded-xl border border-border bg-background p-3 text-sm text-foreground outline-none";
const quietButton = "rounded-full px-4 py-1.5 text-sm text-muted hover:text-foreground";
const primaryButton = "rounded-full bg-foreground px-4 py-1.5 text-sm text-background disabled:opacity-50";

const pad = (n: number) => String(n).padStart(2, "0");
// Local calendar date and time, in the formats the inputs use.
const dayKey = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const toInput = (d: Date) => `${dayKey(d)}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
const addDays = (d: Date, days: number) => new Date(d.getFullYear(), d.getMonth(), d.getDate() + days);
const clock = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", hour12: true });
const timezone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

// The six weeks shown for a month, starting on a Monday.
function gridDays(month: Date): Date[] {
  const offset = (month.getDay() + 6) % 7;
  return Array.from({ length: 42 }, (_, i) => addDays(month, i - offset));
}

function covers(event: Occurrence, day: string): boolean {
  if (event.all_day) return event.start_date! <= day && day <= event.end_date!;
  // An event ending at midnight doesn't belong to the next day.
  const last = new Date(new Date(event.end!).getTime() - 1);
  return dayKey(new Date(event.start!)) <= day && day <= dayKey(last);
}

// The "Calendar" button, its side panel and the edit popup.
export default function CalendarPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [isOpen, setIsOpen] = useState(false);
  const [month, setMonth] = useState(() => new Date(new Date().getFullYear(), new Date().getMonth(), 1));
  const [selected, setSelected] = useState(() => dayKey(new Date()));
  const [events, setEvents] = useState<Occurrence[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [isSaving, setIsSaving] = useState(false);
  // An event in the "deleted but undoable" window
  const [pendingDelete, setPendingDelete] = useState<{
    event: Occurrence;
    scope: string;
    timeoutId: ReturnType<typeof setTimeout>;
  } | null>(null);

  async function loadEvents(shown: Date) {
    const days = gridDays(shown);
    const query = new URLSearchParams({
      start: days[0].toISOString(),
      end: addDays(days[41], 1).toISOString(),
      timezone_name: timezone(),
    });
    try {
      const response = await fetch(`${apiBaseUrl}/api/calendar/occurrences?${query}`);
      if (!response.ok) throw new Error(`Failed to load events: ${response.status}`);
      setEvents((await response.json()) as Occurrence[]);
      setLoadError(null);
    } catch (error) {
      console.error(error);
      setEvents([]);
      setLoadError("Could not load the calendar.");
    }
  }

  function showMonth(next: Date, day?: string) {
    setMonth(next);
    setSelected(day ?? dayKey(next));
    void loadEvents(next);
  }

  function openPanel() {
    setIsOpen(true);
    void loadEvents(month);
  }

  function openDraft(event: Occurrence | null) {
    let start: string;
    let end: string;
    if (!event) {
      start = `${selected}T12:00`;
      end = `${selected}T13:00`;
    } else if (event.all_day) {
      start = event.start_date!;
      end = event.end_date!;
    } else {
      start = toInput(new Date(event.start!));
      end = toInput(new Date(event.end!));
    }
    const seconds = event?.reminder?.seconds;
    const preset = seconds === undefined ? "" : String(seconds);
    const remind = REMINDERS.some(([value]) => value === preset) ? preset : "custom";
    const unit = [86400, 3600, 60].find((u) => seconds && seconds % u === 0) ?? 60;
    setDraft({
      event,
      title: event?.title ?? "",
      location: event?.location ?? "",
      allDay: event?.all_day ?? false,
      start,
      end,
      repeat: event?.repeat ?? "",
      remind,
      amount: remind === "custom" ? String(Math.round(seconds! / unit)) : "30",
      unit,
      every: event?.reminder?.every ?? false,
      initialReminder: `${preset}:${event?.reminder?.every ?? false}`,
      asking: null,
      error: null,
    });
  }

  function updateDraft(changes: Partial<Draft>) {
    setDraft((current) => (current ? { ...current, error: null, asking: null, ...changes } : current));
  }

  function toggleAllDay(allDay: boolean) {
    if (!draft) return;
    updateDraft({
      allDay,
      start: allDay ? draft.start.slice(0, 10) : `${draft.start}T12:00`,
      end: allDay ? draft.end.slice(0, 10) : `${draft.end}T13:00`,
    });
  }

  // Keep the length when the start moves.
  function changeStart(start: string) {
    if (!draft || !start) return;
    const length = new Date(draft.end).getTime() - new Date(draft.start).getTime();
    const moved = new Date(new Date(start).getTime() + length);
    const usable = !Number.isNaN(moved.getTime());
    updateDraft({
      start,
      end: usable ? (draft.allDay ? moved.toISOString().slice(0, 10) : toInput(moved)) : draft.end,
    });
  }

  function reminderChange(d: Draft) {
    const seconds = d.remind === "" ? null : d.remind === "custom" ? Number(d.amount) * d.unit : Number(d.remind);
    const value = `${seconds ?? ""}:${d.every}`;
    return value === d.initialReminder ? null : { seconds, every: d.every };
  }

  async function saveDraft(scope: "one" | "series") {
    if (!draft) return;
    setIsSaving(true);
    const { event, allDay } = draft;
    try {
      const response = await fetch(`${apiBaseUrl}/api/calendar/events${event ? `/${event.id}` : ""}`, {
        method: event ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: draft.title.trim(),
          location: draft.location.trim() || null,
          all_day: allDay,
          ...(allDay
            ? { start_date: draft.start, end_date: draft.end }
            : { start: new Date(draft.start).toISOString(), end: new Date(draft.end).toISOString() }),
          repeat: draft.repeat === "custom" ? null : draft.repeat,
          timezone: timezone(),
          reminder: reminderChange(draft),
          ...(event && { original: event.original, scope }),
        }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : "Could not save the event");
      }
      setDraft(null);
      showMonth(new Date(new Date(draft.start).getFullYear(), new Date(draft.start).getMonth(), 1), draft.start.slice(0, 10));
    } catch (error) {
      console.error(error);
      updateDraft({ error: error instanceof Error ? error.message : "Could not save the event" });
      void loadEvents(month);
    } finally {
      setIsSaving(false);
    }
  }

  function requestSave() {
    if (!draft) return;
    if (!draft.event?.repeats) return void saveDraft("one");
    // A new repeat rule can only mean the whole series.
    if (draft.repeat !== draft.event.repeat) return void saveDraft("series");
    updateDraft({ asking: "save" });
  }

  async function commitDelete(event: Occurrence, scope: string) {
    const query = new URLSearchParams({ original: event.original, scope });
    try {
      const response = await fetch(`${apiBaseUrl}/api/calendar/events/${event.id}?${query}`, { method: "DELETE" });
      if (!response.ok) throw new Error(`Failed to delete event: ${response.status}`);
    } catch (error) {
      console.error(error);
    }
    await loadEvents(month);
  }

  // Hides the event right away and deletes it after 5 seconds, unless undone.
  function softDelete(event: Occurrence, scope: string) {
    if (pendingDelete) {
      clearTimeout(pendingDelete.timeoutId);
      void commitDelete(pendingDelete.event, pendingDelete.scope);
    }
    const timeoutId = setTimeout(() => {
      void commitDelete(event, scope);
      setPendingDelete(null);
    }, 5000);
    setPendingDelete({ event, scope, timeoutId });
    setDraft(null);
  }

  function undoDelete() {
    if (!pendingDelete) return;
    clearTimeout(pendingDelete.timeoutId);
    setPendingDelete(null);
  }

  const visible = events.filter((e) => {
    const gone = pendingDelete?.event;
    if (!gone || e.id !== gone.id) return true;
    return pendingDelete.scope !== "series" && e.original !== gone.original;
  });
  const onDay = visible.filter((e) => covers(e, selected));
  const today = dayKey(new Date());
  const monthName = month.toLocaleDateString([], { month: "long", year: "numeric" });

  return (
    <>
      <button
        type="button"
        onClick={openPanel}
        className="fixed top-4 right-60 z-30 rounded-full border border-border bg-background px-4 py-2 text-xs text-muted hover:text-foreground"
      >
        Calendar
      </button>

      {isOpen && (
        <div className="fixed inset-0 z-40 bg-black/40" onClick={() => setIsOpen(false)}>
          <aside
            className="fixed right-0 top-0 flex h-[100dvh] w-full max-w-md flex-col border border-border bg-background shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border px-4 py-3">
              <h2 className="text-sm font-semibold">Calendar</h2>
              <button type="button" onClick={() => setIsOpen(false)} className="text-muted hover:text-foreground" aria-label="Close panel">
                ×
              </button>
            </div>
            <div className="flex-1 min-h-0 overflow-y-auto p-4">
              <div className="flex items-center justify-between">
                <button type="button" className={quietButton} aria-label="Previous month" onClick={() => showMonth(new Date(month.getFullYear(), month.getMonth() - 1, 1))}>
                  ‹
                </button>
                <button type="button" className="text-sm font-medium" title="Go to today" onClick={() => showMonth(new Date(new Date().getFullYear(), new Date().getMonth(), 1), today)}>
                  {monthName}
                </button>
                <button type="button" className={quietButton} aria-label="Next month" onClick={() => showMonth(new Date(month.getFullYear(), month.getMonth() + 1, 1))}>
                  ›
                </button>
              </div>

              <div className="mt-2 grid grid-cols-7 gap-1 text-center text-xs">
                {WEEKDAYS.map((name) => (
                  <span key={name} className="py-1 text-muted">{name}</span>
                ))}
                {gridDays(month).map((day) => {
                  const key = dayKey(day);
                  const busy = visible.some((e) => covers(e, key));
                  return (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setSelected(key)}
                      aria-pressed={key === selected}
                      aria-label={`${day.toLocaleDateString([], { dateStyle: "full" })}${busy ? ", has events" : ""}`}
                      className={`flex h-10 flex-col items-center justify-center rounded-lg border ${
                        key === selected ? "border-foreground" : "border-transparent hover:border-border"
                      } ${day.getMonth() === month.getMonth() ? "" : "text-muted opacity-50"} ${key === today ? "font-bold underline" : ""}`}
                    >
                      {day.getDate()}
                      <span className={`mt-0.5 h-1 w-1 rounded-full ${busy ? "bg-foreground" : "bg-transparent"}`} />
                    </button>
                  );
                })}
              </div>

              <div className="mt-4 flex items-center justify-between border-t border-border pt-3">
                <h3 className="text-sm font-semibold">
                  {new Date(`${selected}T00:00`).toLocaleDateString([], { weekday: "long", month: "long", day: "numeric" })}
                </h3>
                <button type="button" onClick={() => openDraft(null)} className="rounded-full border border-border px-3 py-1 text-xs text-muted hover:text-foreground">
                  Add event
                </button>
              </div>

              {loadError ? (
                <p role="alert" className="mt-3 text-sm text-red-400">{loadError}</p>
              ) : onDay.length === 0 ? (
                <p className="mt-3 text-sm text-muted">No events this day.</p>
              ) : (
                <ul className="mt-3 space-y-3">
                  {onDay.map((event) => (
                    <li key={`${event.id}:${event.original}`}>
                      <button type="button" onClick={() => openDraft(event)} className="w-full rounded-xl border border-border p-3 text-left text-sm">
                        <p className="break-words">{event.title}</p>
                        <p className="mt-2 text-xs text-muted">
                          {event.all_day ? "All day" : `${clock(event.start!)} – ${clock(event.end!)}`}
                          {event.location && ` · ${event.location}`}
                          {event.repeats && " · Repeats"}
                          {event.reminder && " · Reminder set"}
                        </p>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </aside>
        </div>
      )}

      {draft && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4" onClick={() => setDraft(null)}>
          <form
            className="max-h-full w-full max-w-md overflow-y-auto rounded-2xl border border-border bg-background p-5"
            onClick={(e) => e.stopPropagation()}
            onSubmit={(e) => {
              e.preventDefault();
              requestSave();
            }}
          >
            <h2 className="text-base font-semibold">{draft.event ? "Edit event" : "New event"}</h2>
            <label className="mt-3 block text-xs text-muted">
              Title
              <input className={fieldClass} required autoFocus={!draft.event} maxLength={500} value={draft.title} onChange={(e) => updateDraft({ title: e.target.value })} />
            </label>
            <label className="mt-3 block text-xs text-muted">
              Location
              <input className={fieldClass} maxLength={500} value={draft.location} onChange={(e) => updateDraft({ location: e.target.value })} />
            </label>
            <label className="mt-3 flex items-center gap-2 text-xs text-muted">
              <input type="checkbox" checked={draft.allDay} onChange={(e) => toggleAllDay(e.target.checked)} />
              All day
            </label>
            {(["start", "end"] as const).map((field) => {
              const label = field === "start" ? "Starts" : "Ends";
              const [date, time] = draft[field].split("T");
              const change = (value: string) => (field === "start" ? changeStart(value) : updateDraft({ end: value }));
              return (
                <div key={field} className="mt-3 text-xs text-muted">
                  <label className="block">
                    {label}
                    <input
                      type="date"
                      required
                      min={field === "end" ? draft.start.slice(0, 10) : undefined}
                      className={`${fieldClass} [color-scheme:dark]`}
                      value={date}
                      onChange={(e) => e.target.value && change(draft.allDay ? e.target.value : `${e.target.value}T${time}`)}
                    />
                  </label>
                  {!draft.allDay && date && (
                    <div className="mt-2">
                      <TimeField label={label} value={time} onChange={(next) => change(`${date}T${next}`)} />
                    </div>
                  )}
                </div>
              );
            })}
            <label className="mt-3 block text-xs text-muted">
              Repeat
              <select className={fieldClass} value={draft.repeat} onChange={(e) => updateDraft({ repeat: e.target.value })}>
                {(draft.event?.repeat === "custom" ? [...REPEATS, ["custom", "Custom (keep as is)"]] : REPEATS).map(([value, label]) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </select>
            </label>
            <label className="mt-3 block text-xs text-muted">
              Reminder
              <select className={fieldClass} value={draft.remind} onChange={(e) => updateDraft({ remind: e.target.value })}>
                {REMINDERS.map(([value, label]) => (
                  <option key={value} value={value}>{label}</option>
                ))}
              </select>
            </label>
            {draft.remind === "custom" && (
              <div className="mt-2 flex items-center gap-2 text-xs text-muted">
                <input type="number" min={1} max={Math.floor(2419200 / draft.unit)} required aria-label="Reminder lead time" value={draft.amount} onChange={(e) => updateDraft({ amount: e.target.value })} className="w-24 rounded-full border border-border bg-background px-3 py-1 text-base text-foreground outline-none" />
                <select aria-label="Reminder unit" value={draft.unit} onChange={(e) => updateDraft({ unit: Number(e.target.value) })} className="rounded-full border border-border bg-background px-2 py-1">
                  <option value={60}>minutes</option>
                  <option value={3600}>hours</option>
                  <option value={86400}>days</option>
                </select>
                before
              </div>
            )}
            {draft.remind !== "" && draft.repeat !== "" && (
              <label className="mt-3 block text-xs text-muted">
                Remind me for
                <select className={fieldClass} value={draft.every ? "every" : "one"} onChange={(e) => updateDraft({ every: e.target.value === "every" })}>
                  <option value="one">Just this one</option>
                  <option value="every">Every one</option>
                </select>
              </label>
            )}
            {draft.remind !== "" && draft.allDay && (
              <p className="mt-2 text-xs text-muted">For all-day events, the time counts back from 9:00.</p>
            )}
            {draft.error && <p role="alert" className="mt-3 text-xs text-red-400">{draft.error}</p>}

            {draft.asking ? (
              <div className="mt-4 flex flex-wrap items-center justify-end gap-2">
                <span className="mr-auto text-xs text-muted">This event repeats. {draft.asking === "save" ? "Save" : "Delete"}:</span>
                {(["one", "series"] as const).map((scope) => (
                  <button
                    key={scope}
                    type="button"
                    disabled={isSaving}
                    onClick={() => (draft.asking === "save" ? void saveDraft(scope) : softDelete(draft.event!, scope))}
                    className={draft.asking === "delete" ? "rounded-full bg-red-600 px-4 py-1.5 text-sm text-white" : primaryButton}
                  >
                    {scope === "one" ? "Just this one" : "All of them"}
                  </button>
                ))}
                <button type="button" onClick={() => updateDraft({})} className={quietButton}>Back</button>
              </div>
            ) : (
              <div className="mt-4 flex items-center gap-2">
                {draft.event && (
                  <button
                    type="button"
                    onClick={() => (draft.event!.repeats ? updateDraft({ asking: "delete" }) : softDelete(draft.event!, "one"))}
                    className="rounded-full bg-red-600 px-4 py-1.5 text-sm text-white"
                  >
                    Delete
                  </button>
                )}
                <button type="button" onClick={() => setDraft(null)} className={`ml-auto ${quietButton}`}>Cancel</button>
                <button type="submit" disabled={isSaving || !draft.title.trim()} className={primaryButton}>Save</button>
              </div>
            )}
          </form>
        </div>
      )}

      {pendingDelete && (
        <div className="fixed bottom-28 left-1/2 z-50 flex -translate-x-1/2 items-center gap-3 whitespace-nowrap rounded-full border border-border bg-background px-4 py-2 text-sm shadow-lg">
          <span>Event deleted</span>
          <button type="button" onClick={undoDelete} className="font-medium text-foreground hover:underline">Undo</button>
        </div>
      )}
    </>
  );
}
