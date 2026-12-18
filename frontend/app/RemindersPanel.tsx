"use client";

import { useState } from "react";

// Shape of a reminder as returned by GET /api/reminders
type Reminder = {
  id: string;
  content: string;
  due_at: string;
  repeat: string | null;
  snoozed_until: string | null;
};

// The edit form's state. `originalWhen` tells us whether the time was touched.
type Draft = {
  reminder: Reminder;
  content: string;
  when: string;
  originalWhen: string;
  repeat: string;
  error: string | null;
};

const REPEATS = [
  ["", "Does not repeat"],
  ["daily", "Every day"],
  ["weekdays", "Every weekday"],
  ["weekly", "Every week"],
  ["monthly", "Every month"],
  ["yearly", "Every year"],
];

const fieldClass = "mt-1 w-full rounded-xl border border-border bg-background p-3 text-sm outline-none";

// Format a timestamp the way <input type="datetime-local"> expects it (local time).
function toInputValue(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatWhen(iso: string): string {
  return new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
}

// The "Reminders" button, its side panel and the edit popup.
export default function RemindersPanel({ apiBaseUrl }: { apiBaseUrl: string }) {
  const [isOpen, setIsOpen] = useState(false);
  const [reminders, setReminders] = useState<Reminder[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [isSaving, setIsSaving] = useState(false);
  // A reminder currently in the "deleted but undoable" window
  const [pendingDelete, setPendingDelete] = useState<{
    reminder: Reminder;
    timeoutId: ReturnType<typeof setTimeout>;
  } | null>(null);

  async function loadReminders() {
    setIsLoading(true);
    try {
      const response = await fetch(`${apiBaseUrl}/api/reminders`);
      if (!response.ok) throw new Error(`Failed to load reminders: ${response.status}`);
      setReminders((await response.json()) as Reminder[]);
    } catch (error) {
      console.error(error);
    } finally {
      setIsLoading(false);
    }
  }

  function openPanel() {
    setIsOpen(true);
    void loadReminders();
  }

  function openDraft(reminder: Reminder) {
    const when = toInputValue(reminder.due_at);
    setDraft({
      reminder,
      content: reminder.content,
      when,
      originalWhen: when,
      repeat: reminder.repeat ?? "",
      error: null,
    });
  }

  function updateDraft(changes: Partial<Draft>) {
    setDraft((current) => (current ? { ...current, error: null, ...changes } : current));
  }

  async function saveDraft() {
    if (!draft) return;
    setIsSaving(true);
    try {
      const response = await fetch(`${apiBaseUrl}/api/reminders/${draft.reminder.id}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          content: draft.content.trim(),
          due_at: draft.when === draft.originalWhen ? null : new Date(draft.when).toISOString(),
          repeat: draft.repeat || null,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        throw new Error(typeof body?.detail === "string" ? body.detail : "Could not save the reminder");
      }
      setDraft(null);
      await loadReminders();
    } catch (error) {
      console.error(error);
      updateDraft({ error: error instanceof Error ? error.message : "Could not save the reminder" });
    } finally {
      setIsSaving(false);
    }
  }

  async function commitDelete(id: string) {
    try {
      const response = await fetch(`${apiBaseUrl}/api/reminders/${id}`, { method: "DELETE" });
      if (!response.ok) throw new Error(`Failed to delete reminder: ${response.status}`);
    } catch (error) {
      console.error(error);
    }
  }

  // Hides the reminder right away and deletes it after 5 seconds, unless undone.
  function softDelete(reminder: Reminder) {
    if (pendingDelete) {
      clearTimeout(pendingDelete.timeoutId);
      void commitDelete(pendingDelete.reminder.id);
    }
    const timeoutId = setTimeout(() => {
      void commitDelete(reminder.id);
      setPendingDelete(null);
    }, 5000);
    setPendingDelete({ reminder, timeoutId });
    setDraft(null);
  }

  function undoDelete() {
    if (!pendingDelete) return;
    clearTimeout(pendingDelete.timeoutId);
    setPendingDelete(null);
  }

  const visible = reminders.filter((r) => r.id !== pendingDelete?.reminder.id);

  return (
    <>
      <button
        type="button"
        onClick={openPanel}
        className="fixed top-4 right-32 z-30 rounded-full border border-border bg-background px-4 py-2 text-xs text-muted hover:text-foreground"
      >
        Reminders
      </button>

      {isOpen && (
        <div className="fixed inset-0 z-40 bg-black/40" onClick={() => setIsOpen(false)}>
          <aside
            className="fixed right-0 top-0 flex h-[100dvh] w-full max-w-md flex-col border border-border bg-background shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between border-b border-border px-4 py-3">
              <h2 className="text-sm font-semibold">Reminders</h2>
              <button
                type="button"
                onClick={() => setIsOpen(false)}
                className="text-muted hover:text-foreground"
                aria-label="Close panel"
              >
                ×
              </button>
            </div>
            <div className="flex-1 min-h-0 overflow-y-auto p-10">
              {isLoading ? (
                <p className="text-sm text-muted">Loading...</p>
              ) : visible.length === 0 ? (
                <p className="text-sm text-muted">No reminders. Ask Jarvis to remind you of something!</p>
              ) : (
                <ul className="space-y-3">
                  {visible.map((reminder) => (
                    <li key={reminder.id}>
                      <button
                        type="button"
                        onClick={() => openDraft(reminder)}
                        className="w-full rounded-xl border border-border p-3 text-left text-sm"
                      >
                        <p className="whitespace-pre-wrap break-words">{reminder.content}</p>
                        <p className="mt-2 text-xs text-muted">
                          {formatWhen(reminder.due_at)}
                          {reminder.repeat && ` · ${REPEATS.find(([v]) => v === reminder.repeat)?.[1]}`}
                          {reminder.snoozed_until && ` · Snoozed until ${formatWhen(reminder.snoozed_until)}`}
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
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4"
          onClick={() => setDraft(null)}
        >
          <form
            className="w-full max-w-md rounded-2xl border border-border bg-background p-5"
            onClick={(e) => e.stopPropagation()}
            onSubmit={(e) => {
              e.preventDefault();
              void saveDraft();
            }}
          >
            <h2 className="text-base font-semibold">Edit reminder</h2>
            <label className="mt-3 block text-xs text-muted">
              Reminder
              <textarea
                className={`${fieldClass} resize-none text-foreground field-sizing-content max-h-48`}
                value={draft.content}
                maxLength={500}
                onChange={(e) => updateDraft({ content: e.target.value })}
              />
            </label>
            <label className="mt-3 block text-xs text-muted">
              Date and time
              <input
                type="datetime-local"
                required
                className={`${fieldClass} text-foreground [color-scheme:dark]`}
                value={draft.when}
                onChange={(e) => updateDraft({ when: e.target.value })}
              />
            </label>
            <label className="mt-3 block text-xs text-muted">
              Repeat
              <select
                className={`${fieldClass} text-foreground`}
                value={draft.repeat}
                onChange={(e) => updateDraft({ repeat: e.target.value })}
              >
                {REPEATS.map(([value, label]) => (
                  <option key={value} value={value}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            {draft.error && <p role="alert" className="mt-3 text-xs text-red-400">{draft.error}</p>}
            <div className="mt-4 flex items-center gap-2">
              <button
                type="button"
                onClick={() => softDelete(draft.reminder)}
                className="mr-auto rounded-full bg-red-600 px-4 py-1.5 text-sm text-white"
              >
                Delete
              </button>
              <button
                type="button"
                onClick={() => setDraft(null)}
                className="rounded-full px-4 py-1.5 text-sm text-muted hover:text-foreground"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={isSaving || !draft.content.trim()}
                className="rounded-full bg-foreground px-4 py-1.5 text-sm text-background disabled:opacity-50"
              >
                Save
              </button>
            </div>
          </form>
        </div>
      )}

      {pendingDelete && (
        <div className="fixed bottom-16 left-1/2 z-50 flex -translate-x-1/2 items-center gap-3 whitespace-nowrap rounded-full border border-border bg-background px-4 py-2 text-sm shadow-lg">
          <span>Reminder deleted</span>
          <button type="button" onClick={undoDelete} className="font-medium text-foreground hover:underline">
            Undo
          </button>
        </div>
      )}
    </>
  );
}
