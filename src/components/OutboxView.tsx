"use client";

import { useMemo, useState } from "react";
import { usePanel } from "./Panel";
import { Badge, Btn, Card, EmptyState, Mono, Progress, Stat } from "./ui";
import { formatDuration, formatLocal } from "@/lib/timeutil";
import type { OutboxRow, OutboxStatus } from "@/core/types";

const TONE: Record<OutboxStatus, "info" | "ok" | "bad"> = {
  pending: "info",
  sent: "ok",
  dead: "bad",
};

const LABEL: Record<OutboxStatus, string> = {
  pending: "pending",
  sent: "sent",
  dead: "dead",
};

const FILTERS: Array<OutboxStatus | "all"> = ["all", "pending", "sent", "dead"];

export function OutboxView() {
  const { outbox, status, act, busy, now } = usePanel();
  const [filter, setFilter] = useState<OutboxStatus | "all">("all");
  const maxAttempts = 10;

  const visible = useMemo(
    () =>
      outbox
        .filter((row) => (filter === "all" ? true : row.status === filter))
        .sort((a, b) => {
          const rank = (r: OutboxRow): number => (r.status === "pending" ? 0 : r.status === "dead" ? 1 : 2);
          return rank(a) - rank(b) || (a.nextAttemptAt < b.nextAttemptAt ? -1 : 1);
        }),
    [filter, outbox],
  );

  const counts = status?.counts.outbox;

  return (
    <>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Stat label="pending" value={counts?.pending ?? 0} tone="info" hint="ждут попытки" />
        <Stat label="sent" value={counts?.sent ?? 0} tone="ok" hint="retention: outbox_sent_days" />
        <Stat label="dead" value={counts?.dead ?? 0} tone={counts && counts.dead > 0 ? "bad" : "muted"} hint="не удаляются автоматически" />
        <Stat label="всего" value={counts?.total ?? 0} hint="таблица outbox" />
      </div>

      <Card
        title="Очередь исходящих"
        subtitle="спека §10.4: backoff 5с → 1ч, максимум 10 попыток, 429 retry_after учитывается, permanent → dead сразу"
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {FILTERS.map((f) => (
              <button
                key={f}
                onClick={() => setFilter(f)}
                className={`rounded-md border px-2 py-1 text-[11px] transition-colors ${
                  filter === f
                    ? "border-flux-500/50 bg-flux-500/15 text-flux-400"
                    : "border-ink-600 text-mist-400 hover:border-mist-500"
                }`}
              >
                {f}
              </button>
            ))}
          </div>
        }
      >
        {visible.length === 0 ? (
          <EmptyState
            title="Очередь пуста"
            hint="Создайте напоминание — сообщения каналов появятся здесь, затем станут sent"
          />
        ) : (
          <div className="space-y-2">
            {visible.map((row) => (
              <OutboxRowView key={row.id} row={row} now={now} busy={Boolean(busy[`outbox:${row.id}`])} maxAttempts={maxAttempts} />
            ))}
          </div>
        )}
      </Card>

      <FaultPanel />
    </>
  );
}

function OutboxRowView({
  row,
  now,
  busy,
  maxAttempts,
}: {
  row: OutboxRow;
  now: number;
  busy: boolean;
  maxAttempts: number;
}) {
  const { act } = usePanel();
  const nextMs = new Date(row.nextAttemptAt).getTime() - now;
  return (
    <div className="rounded-lg border border-ink-700 bg-ink-850/70 px-3 py-2.5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <Mono className="text-mist-500">#{row.id}</Mono>
            <Badge tone={row.channel === "telegram" ? "info" : "muted"}>{row.channel}</Badge>
            <Badge tone={TONE[row.status]}>{LABEL[row.status]}</Badge>
            {row.dedupKey && <Badge tone="muted">dedup: {row.dedupKey.slice(0, 28)}</Badge>}
            {row.reminderId !== null && (
              <Mono className="text-[11px] text-mist-500">
                reminder #{row.reminderId} · gen {row.generation}
              </Mono>
            )}
          </div>
          <p className="mt-1.5 whitespace-pre-wrap break-words text-sm text-mist-200">{row.payload.text}</p>
          {row.lastError && (
            <p className="mt-1 break-words text-[12px] text-bad-400">
              ошибка: {row.lastError}
              {row.status === "pending" && (
                <span className="text-mist-500">
                  {" "}
                  · следующая попытка{" "}
                  {nextMs > 0 ? `через ${formatDuration(nextMs)}` : "сейчас"}
                </span>
              )}
            </p>
          )}
        </div>

        <div className="w-[180px] shrink-0">
          <div className="flex items-center justify-between text-[11px] text-mist-500">
            <span>
              попытки {row.attempts}/{maxAttempts}
            </span>
            <Mono>{formatLocal(row.createdAt).slice(-8)}</Mono>
          </div>
          <div className="mt-1">
            <Progress
              value={row.attempts / maxAttempts}
              tone={row.status === "dead" ? "bad" : row.status === "sent" ? "ok" : "info"}
            />
          </div>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {row.status !== "sent" && (
              <Btn
                size="sm"
                loading={busy}
                onClick={() => void act(`outbox:${row.id}`, "outbox.retry", { id: row.id })}
              >
                Повторить
              </Btn>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

function FaultPanel() {
  const { status, act, busy } = usePanel();
  const faults = status?.faults ?? { desktop: false, telegram: false };
  return (
    <Card
      title="Инвакция сбоев каналов"
      subtitle="позволяет увидеть ретраи и переход в dead без реального Telegram"
    >
      <div className="flex flex-wrap items-center gap-2">
        <Btn
          variant={faults.desktop ? "danger" : "ghost"}
          loading={Boolean(busy["fault:desktop"])}
          onClick={() => void act("fault:desktop", "system.fault", { channel: "desktop", enabled: !faults.desktop })}
        >
          desktop: {faults.desktop ? "падает" : "норма"}
        </Btn>
        <Btn
          variant={faults.telegram ? "danger" : "ghost"}
          loading={Boolean(busy["fault:telegram"])}
          onClick={() => void act("fault:telegram", "system.fault", { channel: "telegram", enabled: !faults.telegram })}
        >
          telegram: {faults.telegram ? "падает" : "норма"}
        </Btn>
        <span className="text-[11px] text-mist-500">
          канал telegram включается только при наличии TELEGRAM_BOT_TOKEN и allowlist user_id
        </span>
      </div>
    </Card>
  );
}
