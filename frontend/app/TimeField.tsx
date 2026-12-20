"use client";

import { useCallback, useState } from "react";

const HOURS = Array.from({ length: 12 }, (_, i) => i + 1);
const MINUTES = Array.from({ length: 12 }, (_, i) => i * 5);
const pad = (n: number) => String(n).padStart(2, "0");

const bubble = "flex h-11 min-w-11 shrink-0 items-center justify-center rounded-full border px-3 text-sm";
// The choices in an open column are plain numbers; the current one stands out by weight.
const choice = "flex h-9 min-w-11 shrink-0 items-center justify-center text-sm";

type Props = {
  label: string;
  value: string; // "HH:MM", 24-hour
  onChange: (value: string) => void;
};

// A time shown as bubbles. Tapping the hour or minute opens two scrolling columns.
export default function TimeField({ label, value, onChange }: Props) {
  const [isOpen, setIsOpen] = useState(false);
  const [hours, minute] = value.split(":").map(Number);
  const hour = hours % 12 || 12;
  const isPm = hours >= 12;

  const set = (h: number, m: number, pm: boolean) => onChange(`${pad((h % 12) + (pm ? 12 : 0))}:${pad(m)}`);

  // Start each column at the current choice. Runs only when the column appears.
  const centre = useCallback((column: HTMLDivElement | null) => {
    const current = column?.querySelector<HTMLElement>("[aria-pressed=true]");
    if (column && current) column.scrollTop = current.offsetTop - (column.clientHeight - current.clientHeight) / 2;
  }, []);

  // A time such as 2:07, set by voice or Google, stays listed until another is picked.
  const minutes = MINUTES.includes(minute) ? MINUTES : [...MINUTES, minute].sort((a, b) => a - b);

  const columns = [
    { name: "hour", options: HOURS, current: hour, text: String, pick: (h: number) => set(h, minute, isPm) },
    { name: "minute", options: minutes, current: minute, text: pad, pick: (m: number) => set(hour, m, isPm) },
  ];

  return (
    <div role="group" aria-label={`${label} time`}>
      <div className="flex items-center gap-1">
        {columns.map((column, i) => (
          <div key={column.name} className="flex items-center gap-1">
            {i > 0 && <span className="text-muted">:</span>}
            <button
              type="button"
              onClick={() => setIsOpen(!isOpen)}
              aria-expanded={isOpen}
              aria-label={`${label} ${column.name}: ${column.text(column.current)}`}
              className={`${bubble} ${isOpen ? "border-foreground" : "border-border"} text-foreground`}
            >
              {column.text(column.current)}
            </button>
          </div>
        ))}
        <button
          type="button"
          onClick={() => set(hour, minute, !isPm)}
          aria-label={`${label}: ${isPm ? "PM" : "AM"}, tap to change`}
          className={`${bubble} border-border text-foreground hover:border-foreground ml-1`}
        >
          {isPm ? "PM" : "AM"}
        </button>
      </div>

      {isOpen && (
        <div className="mt-2 flex justify-center gap-6 rounded-2xl border border-border p-2">
          {columns.map((column) => (
            <div
              key={column.name}
              ref={centre}
              className="relative flex h-44 flex-col items-center gap-1 overflow-y-auto overscroll-contain px-2 [scrollbar-width:none]"
            >
              {column.options.map((option) => (
                <button
                  key={option}
                  type="button"
                  onClick={() => column.pick(option)}
                  aria-pressed={option === column.current}
                  aria-label={`${column.text(option)} ${column.name}`}
                  className={`${choice} ${option === column.current ? "text-lg font-bold text-foreground" : "text-muted hover:text-foreground"}`}
                >
                  {column.text(option)}
                </button>
              ))}
            </div>
          ))}
          <button type="button" onClick={() => setIsOpen(false)} className="self-end pb-1 text-xs text-muted hover:text-foreground">
            Done
          </button>
        </div>
      )}
    </div>
  );
}
