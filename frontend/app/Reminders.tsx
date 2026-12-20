"use client";

import { useEffect, useRef, useState } from "react";

// Shape of a reminder as returned by GET /api/reminders/due
type Reminder = {
  id: string;
  content: string;
  due_at: string;
  repeat: string | null;
  snoozed_until: string | null;
};

type Props = {
  apiBaseUrl: string;
  undoToken: string | null;
  undoLabel: string | null;
  onUndoClose: () => void;
  onAlert: (text: string) => void;
};

const SNOOZES: [string, number][] = [
  ["1 min", 60],
  ["10 min", 600],
  ["1 hour", 3600],
];

const buttonClass = "rounded-full border border-border px-3 py-1 text-xs text-muted hover:text-foreground";

// Due-reminder alerts and the Undo bar shown after a reminder is set or changed.
export default function Reminders({ apiBaseUrl, undoToken, undoLabel, onUndoClose, onAlert }: Props) {
  const [due, setDue] = useState<Reminder[]>([]);
  // The alert whose custom snooze field is open, and what has been typed into it.
  const [custom, setCustom] = useState<{ id: string; amount: string; unit: number } | null>(null);
  // Alerts already spoken, so each one is read out once.
  const announced = useRef<Set<string>>(new Set());
  // The polling effect runs once, so it reaches the latest callback through a ref.
  const onAlertRef = useRef(onAlert);
  useEffect(() => {
    onAlertRef.current = onAlert;
  });

  useEffect(() => {
    async function poll() {
      try {
        const response = await fetch(`${apiBaseUrl}/api/reminders/due`);
        if (!response.ok) return;
        const data = (await response.json()) as Reminder[];
        setDue(data);
        const fresh = data.filter(
          (r) => !announced.current.has(`${r.id}:${r.snoozed_until ?? r.due_at}`),
        );
        fresh.forEach((r) => announced.current.add(`${r.id}:${r.snoozed_until ?? r.due_at}`));
        // One announcement, so several missed reminders don't cut each other off.
        if (fresh.length) onAlertRef.current(`Reminder: ${fresh.map((r) => r.content).join(". ")}`);
      } catch (error) {
        console.error(error);
      }
    }
    void poll();
    const interval = setInterval(poll, 2000) // short, so "in 30 seconds" is on time;
    return () => clearInterval(interval);
  }, [apiBaseUrl]);

  // The Undo bar goes away on its own.
  useEffect(() => {
    if (!undoToken) return;
    const timeoutId = setTimeout(onUndoClose, 10000);
    return () => clearTimeout(timeoutId);
    // onUndoClose is recreated on every render; only a new token restarts the timer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [undoToken]);

  async function post(path: string, body?: object) {
    try {
      const response = await fetch(`${apiBaseUrl}/api/reminders/${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!response.ok) throw new Error(`Reminder request failed: ${response.status}`);
      return true;
    } catch (error) {
      console.error(error);
      return false;
    }
  }

  async function answer(reminder: Reminder, path: string, body: object) {
    if (await post(`${reminder.id}/${path}`, body)) {
      setDue((current) => current.filter((r) => r.id !== reminder.id));
    }
  }

  return (
    <>
      {due.length > 0 && (
        <div className="fixed left-1/2 top-16 z-50 max-h-[60dvh] w-[calc(100%-2rem)] max-w-sm -translate-x-1/2 space-y-2 overflow-y-auto">
          {due.map((r) => (
            <div key={r.id} role="alert" className="rounded-xl border border-border bg-background p-3 text-sm shadow-lg">
              <p className="break-words">⏰ {r.content}</p>
              <p className="mt-1 text-xs text-muted">{new Date(r.due_at).toLocaleString()}</p>
              <div className="mt-3 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => answer(r, "dismiss", { due_at: r.due_at })}
                  className="rounded-full bg-foreground px-3 py-1 text-xs text-background"
                >
                  Done
                </button>
                {SNOOZES.map(([label, seconds]) => (
                  <button key={label} type="button" onClick={() => answer(r, "snooze", { seconds })} className={buttonClass}>
                    Snooze {label}
                  </button>
                ))}
                <button
                  type="button"
                  onClick={() => setCustom(custom?.id === r.id ? null : { id: r.id, amount: "5", unit: 60 })}
                  className={buttonClass}
                >
                  Custom
                </button>
              </div>
              {custom?.id === r.id && (
                <form
                  className="mt-2 flex items-center gap-2"
                  onSubmit={(e) => {
                    e.preventDefault();
                    void answer(r, "snooze", { seconds: Number(custom.amount) * custom.unit });
                    setCustom(null);
                  }}
                >
                  <input
                    type="number"
                    min={1}
                    max={Math.floor(604800 / custom.unit)}
                    required
                    autoFocus
                    aria-label="Snooze length"
                    value={custom.amount}
                    onChange={(e) => setCustom({ ...custom, amount: e.target.value })}
                    className="w-20 rounded-full border border-border bg-background px-3 py-1 text-base outline-none"
                  />
                  <select
                    aria-label="Snooze unit"
                    value={custom.unit}
                    onChange={(e) => setCustom({ ...custom, unit: Number(e.target.value) })}
                    className="rounded-full border border-border bg-background px-2 py-1 text-xs"
                  >
                    <option value={1}>seconds</option>
                    <option value={60}>minutes</option>
                    <option value={3600}>hours</option>
                  </select>
                  <button type="submit" className={buttonClass}>
                    Snooze
                  </button>
                </form>
              )}
            </div>
          ))}
        </div>
      )}

      {undoToken && (
        <div className="fixed left-1/2 top-16 z-30 flex -translate-x-1/2 items-center gap-3 whitespace-nowrap rounded-full border border-border bg-background px-4 py-2 text-xs shadow-lg">
          <span>{undoLabel ?? "Reminders updated"}</span>
          <button
            type="button"
            onClick={async () => {
              if (await post(`undo/${undoToken}`)) onUndoClose();
            }}
            className="font-medium text-foreground hover:underline"
          >
            Undo
          </button>
        </div>
      )}
    </>
  );
}
