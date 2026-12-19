"use client";

import { useMemo, useState } from "react";
import { usePanel } from "./Panel";
import { Badge, Btn, Card, EmptyState, Mono, inputClass } from "./ui";
import { formatLocal } from "@/lib/timeutil";
import type { AuditRow } from "@/core/types";

const RESULT_TONE = (result: string): "ok" | "bad" | "warn" | "muted" => {
  if (result === "ok") return "ok";
  if (result === "error" || result === "denied") return "bad";
  if (result === "duplicate") return "warn";
  return "muted";
};

export function AuditView() {
  const { audit, act, busy, status } = usePanel();
  const [action, setAction] = useState("");
  const [search, setSearch] = useState("");
  const [open, setOpen] = useState<number | null>(null);

  const actions = useMemo(
    () => [...new Set(audit.map((row) => row.action))].sort(),
    [audit],
  );

  const visible = useMemo(() => {
    const q = search.trim().toLowerCase();
    return audit
      .filter((row) => (action ? row.action === action : true))
      .filter((row) =>
        q
          ? JSON.stringify(row).toLowerCase().includes(q)
          : true,
      );
  }, [action, audit, search]);

  return (
    <>
      <div className="grid gap-3 lg:grid-cols-[minmax(0,1fr)_auto]">
        <Card
          title="Журнал событий"
          subtitle="audit_log: кто, что и с каким результатом; аргументы редактируются по ключам token/secret/api_key/password"
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <select className={`${inputClass} h-[30px] py-0 text-[12px]`} value={action} onChange={(e) => setAction(e.target.value)}>
                <option value="">все действия</option>
                {actions.map((a) => (
                  <option key={a} value={a}>
                    {a}
                  </option>
                ))}
              </select>
              <input
                className={`${inputClass} h-[30px] w-[180px] py-0 text-[12px]`}
                placeholder="поиск"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
              />
              <Btn size="sm" loading={Boolean(busy["audit:filter"])} onClick={() => void act("audit:filter", "audit.list", { limit: 200, action: action || undefined, search: search || undefined })}>
                Обновить
              </Btn>
            </div>
          }
        >
          {visible.length === 0 ? (
            <EmptyState title="Записей нет" hint="журнал пополняется действиями панели и ядра" />
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-[13px]">
                <thead>
                  <tr className="text-[10px] uppercase tracking-[0.14em] text-mist-500">
                    <th className="py-1.5 pr-3 font-medium">время</th>
                    <th className="py-1.5 pr-3 font-medium">actor</th>
                    <th className="py-1.5 pr-3 font-medium">действие</th>
                    <th className="py-1.5 pr-3 font-medium">цель</th>
                    <th className="py-1.5 pr-3 font-medium">результат</th>
                    <th className="py-1.5 font-medium">детали</th>
                  </tr>
                </thead>
                <tbody>
                  {visible.map((row) => (
                    <AuditRowView key={row.id} row={row} open={open === row.id} onToggle={() => setOpen(open === row.id ? null : row.id)} />
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>

        <Card title="Retention" subtitle="точка применения лимитов журнала">
          <div className="space-y-2 text-[13px] text-mist-300">
            <p>
              audit: <Mono>{String(audit.length)}</Mono> записей загружено
            </p>
            <p className="text-mist-500">
              лимиты берутся из policy.retention: события 30д, аудит 180д, sent-сообщения 7д.
            </p>
            <Btn size="sm" loading={Boolean(busy["housekeeping"])} onClick={() => void act("housekeeping", "housekeeping.run", {})}>
              Выполнить очистку
            </Btn>
            <p className="text-[11px] text-mist-500">
              dead-записи outbox автоматической очистке не подлежат (спека §10.4).
            </p>
          </div>
        </Card>
      </div>
    </>
  );
}

function AuditRowView({ row, open, onToggle }: { row: AuditRow; open: boolean; onToggle: () => void }) {
  return (
    <>
      <tr
        onClick={onToggle}
        className="cursor-pointer border-t border-ink-800 align-top transition-colors hover:bg-ink-850/60"
      >
        <td className="py-1.5 pr-3 whitespace-nowrap font-mono text-[11px] text-mist-400">
          {row.ts.slice(11, 23)}
          <div className="text-[10px] text-mist-500">{formatLocal(row.ts).slice(0, 5)}</div>
        </td>
        <td className="py-1.5 pr-3 whitespace-nowrap text-[12px] text-mist-300">
          {row.actor}
          {row.actorId && <div className="font-mono text-[10px] text-mist-500">{row.actorId.slice(0, 8)}</div>}
        </td>
        <td className="py-1.5 pr-3 whitespace-nowrap font-mono text-[12px] text-flux-400">{row.action}</td>
        <td className="py-1.5 pr-3 font-mono text-[11px] text-mist-400">{row.target ?? "—"}</td>
        <td className="py-1.5 pr-3">
          <Badge tone={RESULT_TONE(row.result)}>{row.result}</Badge>
        </td>
        <td className="py-1.5 text-[12px] text-mist-300">
          {row.detail ?? (row.reminderId !== null ? `reminder ${row.reminderId}` : "—")}
        </td>
      </tr>
      {open && (
        <tr className="border-t border-ink-800 bg-ink-950/60">
          <td colSpan={6} className="px-2 py-2">
            <Mono className="break-all text-mist-400">{JSON.stringify(row.argsRedacted ?? null)}</Mono>
          </td>
        </tr>
      )}
    </>
  );
}
