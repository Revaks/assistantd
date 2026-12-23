"use client";

import { useMemo, useState } from "react";
import { usePanel } from "./Panel";
import { Badge, Btn, Card, EmptyState, Field, Mono, inputClass } from "./ui";
import { formatDuration, formatLocal } from "@/lib/timeutil";
import type { Reminder, ReminderStatus } from "@/core/types";

const QUICK = ["1m", "5m", "10m", "30m", "1h", "1d"];

const STATUS_META: Record<ReminderStatus, { tone: "info" | "ok" | "warn" | "muted" | "bad"; label: string }> = {
  pending: { tone: "info", label: "ожидает" },
  notified: { tone: "warn", label: "уведомлено" },
  done: { tone: "ok", label: "готово" },
  cancelled: { tone: "muted", label: "отменено" },
};

const FILTERS: Array<{ id: ReminderStatus | "all"; label: string }> = [
  { id: "all", label: "все" },
  { id: "pending", label: "ожидает" },
  { id: "notified", label: "уведомлено" },
  { id: "done", label: "готово" },
  { id: "cancelled", label: "отменено" },
];

export function RemindersView() {
  const { reminders, status, act, busy, now, lastError, queueSize } = usePanel();
  const [text, setText] = useState("");
  const [mode, setMode] = useState<"in" | "at">("in");
  const [duration, setDuration] = useState("10m");
  const [at, setAt] = useState("");
  const [filter, setFilter] = useState<ReminderStatus | "all">("all");
  const [search, setSearch] = useState("");

  const limit = status?.channels.effective_text_limit ?? 4096;
  const submitting = busy["reminder:add"];

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    return reminders
      .filter((r) => (filter === "all" ? true : r.status === filter))
      .filter((r) => (q ? r.text.toLowerCase().includes(q) || String(r.id) === q : true))
      .sort((a, b) => (a.dueAt < b.dueAt ? -1 : a.dueAt > b.dueAt ? 1 : b.id - a.id));
  }, [filter, reminders, search]);

  const submit = async (): Promise<void> => {
    const params = mode === "in" ? { in: duration.trim() } : { at: toIso(at) };
    await act("reminder:add", "reminders.add", { text, ...params });
    setText("");
  };

  return (
    <>
      <Card
        title="Новое напоминание"
        subtitle="JSON-RPC reminders.add: ровно одно из полей in (длительность) или at (ISO 8601)"
        actions={
          <Badge tone="muted">
            очередь действий: {queueSize} · лимит текста {limit}
          </Badge>
        }
      >
        <div className="space-y-3">
          <Field
            label="Текст"
            right={
              <span className={`font-mono text-[11px] ${text.length > limit ? "text-bad-400" : "text-mist-500"}`}>
                {text.length}/{limit}
              </span>
            }
            hint="пустой текст и превышение лимита отклоняются кодом -32602; в журнал текст не копируется"
          >
            <textarea
              className={`${inputClass} min-h-[70px] resize-y`}
              value={text}
              onChange={(e) => setText(e.target.value)}
              placeholder="Сделать перерыв и выйти на воздух"
            />
          </Field>

          <div className="grid gap-3 sm:grid-cols-[auto_minmax(0,1fr)]">
            <div className="flex gap-1 rounded-lg border border-ink-700 bg-ink-850 p-1">
              {(["in", "at"] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => setMode(m)}
                  className={`rounded-md px-3 py-1.5 text-sm transition-colors ${
                    mode === m ? "bg-flux-500/20 text-flux-400" : "text-mist-400 hover:text-mist-200"
                  }`}
                >
                  {m === "in" ? "через" : "на время"}
                </button>
              ))}
            </div>

            {mode === "in" ? (
              <div className="flex flex-wrap items-center gap-2">
                <input
                  className={`${inputClass} max-w-[140px] font-mono`}
                  value={duration}
                  onChange={(e) => setDuration(e.target.value)}
                  placeholder="10m"
                />
                {QUICK.map((q) => (
                  <button
                    key={q}
                    onClick={() => setDuration(q)}
                    className={`rounded-md border px-2 py-1 font-mono text-[11px] transition-colors ${
                      duration === q
                        ? "border-flux-500/50 bg-flux-500/15 text-flux-400"
                        : "border-ink-600 text-mist-400 hover:border-mist-500"
                    }`}
                  >
                    {q}
                  </button>
                ))}
              </div>
            ) : (
              <input
                type="datetime-local"
                className={`${inputClass} font-mono`}
                value={at}
                onChange={(e) => setAt(e.target.value)}
              />
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Btn variant="primary" loading={submitting} onClick={() => void submit()} disabled={!text.trim()}>
              Создать
            </Btn>
            <span className="text-[11px] text-mist-500">
              правило валидации единое для at и in: время срабатывания не в прошлом
            </span>
          </div>

          {lastError && (
            <div className="rounded-lg border border-bad-400/40 bg-bad-400/10 px-3 py-2 text-sm text-bad-400">
              <Mono>{lastError.label}</Mono> · {lastError.message}
            </div>
          )}
        </div>
      </Card>

      <Card
        title="Очередь напоминаний"
        subtitle="кнопки работают даже во время фонового обновления состояния"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {FILTERS.map((f) => (
              <button
                key={f.id}
                onClick={() => setFilter(f.id)}
                className={`rounded-md border px-2 py-1 text-[11px] transition-colors ${
                  filter === f.id
                    ? "border-flux-500/50 bg-flux-500/15 text-flux-400"
                    : "border-ink-600 text-mist-400 hover:border-mist-500"
                }`}
              >
                {f.label}
              </button>
            ))}
            <input
              className={`${inputClass} h-[26px] w-[150px] py-0 text-[12px]`}
              placeholder="поиск по тексту или id"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>
        }
      >
        {visible.length === 0 ? (
          <EmptyState
            title="Напоминаний нет"
            hint={
              status?.mode === "daemon"
                ? "Создайте через форму выше — напоминание попадёт в Python-демон"
                : "Создайте через форму выше или на вкладке «Система» нажмите «симулировать просроченные»"
            }
          />
        ) : (
          <div className="space-y-2">
            {visible.map((row) => (
              <ReminderRow key={row.id} row={row} now={now} busy={Boolean(busy[`reminder:${row.id}`])} />
            ))}
          </div>
        )}
      </Card>
    </>
  );
}

function ReminderRow({ row, now, busy }: { row: Reminder; now: number; busy: boolean }) {
  const { act, status } = usePanel();
  const meta = STATUS_META[row.status];
  const dueMs = new Date(row.dueAt).getTime();
  const delta = dueMs - now;
  const active = row.status === "pending" || row.status === "notified";
  const snoozeOptions = [1, 5, 15]; // Python-демон принимает минуты 1..10080, встроенное ядро — 1..1440

  return (
    <div
      className={`rounded-lg border px-3 py-2.5 transition-colors ${
        active ? "border-ink-700 bg-ink-850/70" : "border-ink-800 bg-ink-900/50"
      } ${busy ? "opacity-70" : ""}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <Mono className="text-mist-500">#{row.id}</Mono>
            <Badge tone={meta.tone}>{meta.label}</Badge>
            {row.misfire && <Badge tone="warn">misfire</Badge>}
            {row.snoozeCount > 0 && <Badge tone="muted">snooze ×{row.snoozeCount}</Badge>}
            {status?.mode !== "daemon" && <Badge tone="muted">gen {row.generation}</Badge>}
          </div>
          <p className="mt-1.5 whitespace-pre-wrap break-words text-sm text-mist-200">{row.text}</p>
          <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-mist-500">
            <span>
              {row.createdAt ? `создан ${formatLocal(row.createdAt)} · ` : ""}
              {row.createdBy}
            </span>
            {row.notifiedAt && <span>уведомлён {formatLocal(row.notifiedAt)}</span>}
          </div>
        </div>

        <div className="text-right">
          <div className={`font-mono text-sm ${delta < 0 && active ? "text-warn-400" : "text-mist-300"}`}>
            {active
              ? delta >= 0
                ? `через ${formatDuration(delta)}`
                : `просрочено на ${formatDuration(-delta)}`
              : "—"}
          </div>
          <Mono className="text-[11px] text-mist-500">{row.dueAt.slice(0, 19).replace("T", " ")}Z</Mono>
        </div>
      </div>

      {active && (
        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <Btn size="sm" variant="primary" loading={busy} onClick={() => void act(`reminder:${row.id}`, "reminders.done", { id: row.id })}>
            Готово
          </Btn>
          {snoozeOptions.map((minutes) => (
            <Btn
              key={minutes}
              size="sm"
              loading={busy}
              onClick={() => void act(`reminder:${row.id}`, "reminders.snooze", { id: row.id, minutes })}
            >
              +{minutes}м
            </Btn>
          ))}
          <Btn size="sm" variant="danger" loading={busy} onClick={() => void act(`reminder:${row.id}`, "reminders.cancel", { id: row.id })}>
            Отменить
          </Btn>
        </div>
      )}
    </div>
  );
}

function toIso(value: string): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toISOString();
}
