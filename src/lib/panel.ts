"use client";

import { RPC_LABELS } from "./rpcLabels";
import type { AuditRow, OutboxRow, Reminder } from "@/core/types";

export interface StatusSnapshot {
  version: string;
  mode: "embedded" | "daemon";
  /** Явный транспорт daemon-режима (http/socket), даже если ASSISTANTD_RPC_URL некорректен. */
  daemon_transport?: "http" | "socket" | null;
  worker: string;
  lease_held: boolean;
  started_at: string;
  uptime_seconds: number;
  storage: { kind: string; note: string | null; schema_version: number; tables: number; expected_tables: number };
  scheduler: { ticks: number; last_tick_at: string | null; tick_age_seconds: number | null; last_housekeeping_at: string | null };
  counts: {
    reminders: { pending: number; notified: number; done: number; cancelled: number; total: number };
    outbox: { pending: number; sent: number; dead: number; total: number };
  };
  channels: { desktop: boolean; telegram: boolean; enabled: string[]; text_limit: number; effective_text_limit: number };
  config: { hash: string; error: string | null };
  http: {
    enabled: boolean;
    bind: string;
    port: number;
    allowed_cidrs: string[];
    max_failed_auth: number;
    auth_window_seconds: number;
  };
  socket: { path: string | null; reachable: boolean | null; env_required: boolean };
  /** HTTP JSON-RPC Python-демона (ASSISTANTD_RPC_URL); в embedded/сокет-режиме url = null. */
  rpc: {
    url: string | null;
    reachable: boolean | null;
    token_configured: boolean;
    error: string | null;
  };
  faults: { desktop: boolean; telegram: boolean };
  session_id?: string;
}

export interface Bootstrap {
  status: StatusSnapshot;
  reminders: Reminder[];
  outbox: OutboxRow[];
  audit: AuditRow[];
}

export class PanelRpcError extends Error {
  readonly code: number;
  readonly label: string;

  constructor(code: number, message: string, label?: string) {
    super(message);
    this.name = "PanelRpcError";
    this.code = code;
    // daemon-режим может прислать свою подпись (data.label): у Python коды -32002/-32003 значат иное
    this.label = label ?? RPC_LABELS[code] ?? "ERROR";
  }
}

let requestId = 0;

export async function rpcCall<T>(
  method: string,
  params: Record<string, unknown> = {},
  webToken?: string | null,
): Promise<T> {
  requestId += 1;
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (webToken) headers["x-assistantd-token"] = webToken;
  const res = await fetch("/api/control", {
    method: "POST",
    headers,
    credentials: "same-origin",
    body: JSON.stringify({ jsonrpc: "2.0", id: requestId, method, params }),
  });
  type RpcEnvelope = {
    result?: T;
    error?: { code: number; message: string; data?: { label?: unknown } };
  };
  let payload: RpcEnvelope | null = null;
  try {
    payload = (await res.json()) as RpcEnvelope;
  } catch {
    throw new PanelRpcError(-32603, `транспорт: ответ не JSON (HTTP ${res.status})`);
  }
  if (payload?.error) {
    const hint = payload.error.data?.label;
    throw new PanelRpcError(
      payload.error.code,
      payload.error.message,
      typeof hint === "string" && hint ? hint : undefined,
    );
  }
  if (!res.ok && payload?.result === undefined) {
    throw new PanelRpcError(-32003, `HTTP ${res.status}`);
  }
  return (payload?.result ?? null) as T;
}

const noop = (): void => undefined;

/**
 * Очередь действий (фикс P0-6).
 *
 * Прежняя панель молча игнорировала клик, если шёл фоновый poll. Здесь:
 *  — пользовательские действия сериализуются в очереди и выполняются все до единого;
 *  — фоновое обновление идёт в собственном слоте и не участвует в очереди.
 */
export function createActionQueue() {
  let tail: Promise<void> = Promise.resolve();
  let depth = 0;
  const listeners = new Set<(n: number) => void>();

  const setDepth = (n: number) => {
    depth = n;
    for (const l of listeners) l(n);
  };

  return {
    get size(): number {
      return depth;
    },
    onDepthChange(listener: (n: number) => void): () => void {
      listeners.add(listener);
      listener(depth);
      return () => listeners.delete(listener);
    },
    push<T>(task: () => Promise<T>): Promise<T> {
      setDepth(depth + 1);
      const run = tail.then(task, task);
      tail = run.then(noop, noop);
      void run.finally(() => setDepth(Math.max(0, depth - 1)));
      return run;
    },
  };
}

export type ActionQueue = ReturnType<typeof createActionQueue>;
