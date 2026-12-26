/**
 * Клиент Python-демона (спека §10.5, §10.1).
 *
 * Боевой режим панели: вызовы идут в HTTP JSON-RPC Python-демона (`POST /rpc`,
 * bearer-токен) — или, как legacy fallback, в Unix-сокет. Методы Python
 * (`reminders.*`, `system.status`, `doctor`, `config.reload`) строгие к лишним
 * полям, а ответы — в snake_case; поэтому здесь одна адаптация: параметры
 * панели превращаются в то, что принимает демон, а ответы — в типы стенда.
 */
import { RPC_CODES, RpcError } from "@/lib/rpc";
import { formatUtc } from "@/lib/timeutil";
import type { Reminder, ReminderStatus } from "@/core/types";
import { TEXT_LIMIT } from "@/core/types";
import { EXPECTED_TABLES } from "@/core/types";
import type { StatusSnapshot } from "@/lib/panel";
import { socketCall } from "./socket";

export type DaemonTransport = "http" | "socket";

export interface DaemonEndpoint {
  transport: DaemonTransport;
  /** Нормализованный URL демона (`http://127.0.0.1:8787/rpc`) без credentials/query. */
  url: string | null;
  token: string | null;
  socketPath: string | null;
  reachable: boolean | null;
  /** Почему транспорт не настроен (некорректный URL/токен), без значения env. */
  error?: string | null;
}

export interface DaemonRequest {
  jsonrpc: "2.0";
  id: number | string;
  method: string;
  params?: Record<string, unknown>;
}

/** Методы, которые Python-демон отдаёт по HTTP JSON-RPC (src/assistantd/api.py). */
export const DAEMON_METHODS = [
  "system.status",
  "reminders.add",
  "reminders.list",
  "reminders.done",
  "reminders.snooze",
  "reminders.cancel",
  "monitors.list",
  "monitors.get",
  "rules.list",
  "rules.enable",
  "rules.disable",
  "runs.list",
  "runs.get",
  "jobs.list",
  "jobs.get",
  "jobs.run",
  "outbox.list",
  "outbox.retry",
  "audit.tail",
  "audit.list",
  "config.get",
  "config.apply",
  "config.reload",
  "doctor",
  "housekeeping.run",
  "system.fault",
  "system.simulate",
  "system.alert",
  "system.methods",
  "system.paths",
  "system.api_token",
  "llm.status",
  "llm.ask",
  "llm.propose_config",
] as const;

const KNOWN_METHODS = new Set<string>(DAEMON_METHODS);

/**
 * Адрес `POST /rpc` из значения ASSISTANTD_RPC_URL: база (`http://host:port`)
 * получает путь `/rpc`, полный URL с `/rpc` остаётся как есть. Иное — null.
 */
export function rpcEndpointUrl(baseUrl: string): string | null {
  let parsed: URL;
  try {
    parsed = new URL(baseUrl);
  } catch {
    return null;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
  if (!parsed.hostname) return null;
  if (parsed.username || parsed.password) return null; // токен только в заголовке, не в URL
  if (parsed.search || parsed.hash) return null;       // секреты в query/fragment не принимаются
  const path = parsed.pathname.replace(/\/+$/, "");
  if (path === "") parsed.pathname = "/rpc";
  else if (path.endsWith("/rpc")) parsed.pathname = path;
  else return null;
  return parsed.toString();
}

function unsupportedMethod(method: string): RpcError {
  return new RpcError(
    RPC_CODES.METHOD_NOT_FOUND,
    `метод ${method} не поддерживается HTTP JSON-RPC Python-демона (доступны: ${DAEMON_METHODS.join(", ")})`,
  );
}

/** Ошибка HTTP-статуса демона в терминах кодов стенда; тело и токен не цитируются. */
function httpStatusError(status: number, retryAfter: string | null): RpcError {
  switch (status) {
    case 401:
      return new RpcError(
        RPC_CODES.POLICY_DENIED,
        "HTTP API демона: неверный или отсутствующий bearer-токен (проверьте ASSISTANTD_RPC_TOKEN)",
      );
    case 403:
      return new RpcError(RPC_CODES.POLICY_DENIED, "HTTP API демона: адрес панели вне allowed_cidrs демона");
    case 429:
      return new RpcError(
        RPC_CODES.UNAVAILABLE,
        `HTTP API демона: слишком много неудачных попыток${retryAfter ? `, повторите через ${retryAfter} с` : ""}`,
      );
    case 413:
      return new RpcError(RPC_CODES.INVALID_REQUEST, "тело больше лимита HTTP API демона (1 МиБ)");
    default:
      return new RpcError(RPC_CODES.UNAVAILABLE, `HTTP API демона: HTTP ${status}`);
  }
}

/** Один JSON-RPC запрос в HTTP JSON-RPC демона; ошибки — RpcError с кодом стенда. */
export async function httpRpcCall(
  baseUrl: string,
  token: string | null,
  request: DaemonRequest,
  timeoutMs = 5000,
): Promise<unknown> {
  const endpoint = rpcEndpointUrl(baseUrl);
  if (!endpoint) {
    throw new RpcError(
      RPC_CODES.UNAVAILABLE,
      "ASSISTANTD_RPC_URL должен быть http(s)-URL демона без credentials и query, например http://127.0.0.1:8787",
    );
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  let status = 0;
  let retryAfter: string | null = null;
  let text = "";
  try {
    const headers: Record<string, string> = { "content-type": "application/json" };
    if (token) headers.authorization = `Bearer ${token}`;
    const response = await fetch(endpoint, {
      method: "POST",
      headers,
      body: JSON.stringify(request),
      signal: controller.signal,
      cache: "no-store",
      redirect: "error", // токен не должен уйти на чужой адрес по редиректу
    });
    status = response.status;
    retryAfter = response.headers.get("retry-after");
    text = await response.text();
  } catch (err) {
    if (controller.signal.aborted) {
      throw new RpcError(RPC_CODES.UNAVAILABLE, `HTTP API демона не ответил за ${timeoutMs} мс`);
    }
    // err.message у fetch может цитировать значение заголовка (то есть токен) и тело —
    // клиенту уходит только безопасный код причины (ECONNREFUSED и т.п.).
    const cause = (err as { cause?: { code?: unknown } })?.cause?.code;
    const reason = typeof cause === "string" ? ` (${cause})` : "";
    throw new RpcError(RPC_CODES.UNAVAILABLE, `HTTP API демона недоступен${reason}`);
  } finally {
    clearTimeout(timer);
  }
  if (status < 200 || status >= 300) throw httpStatusError(status, retryAfter);

  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    // текст ошибки JSON.parse цитирует тело ответа — клиенту оно не нужно
    throw new RpcError(RPC_CODES.INTERNAL_ERROR, "некорректный ответ демона: не JSON");
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new RpcError(RPC_CODES.INTERNAL_ERROR, "некорректный ответ демона: ожидался объект JSON-RPC");
  }
  const envelope = parsed as { result?: unknown; error?: { code?: unknown; message?: unknown } };
  if (envelope.error !== undefined && envelope.error !== null) {
    const code = typeof envelope.error.code === "number" ? envelope.error.code : RPC_CODES.INTERNAL_ERROR;
    const message =
      typeof envelope.error.message === "string" ? envelope.error.message : "ошибка демона";
    // daemon_reply: ошибка пришла от Python-демона (а не от нашего HTTP-клиента)
    throw new RpcError(code, message, { daemon_reply: true });
  }
  return envelope.result ?? null;
}

/**
 * Проверка доступности HTTP-сервера демона: любой HTTP-ответ (даже 405 на
 * OPTIONS) значит, что сервер на месте; неудачная аутентификация не тратится.
 */
export async function httpRpcAvailable(baseUrl: string, timeoutMs = 1500): Promise<boolean> {
  const endpoint = rpcEndpointUrl(baseUrl);
  if (!endpoint) return false;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    await fetch(endpoint, {
      method: "OPTIONS",
      signal: controller.signal,
      cache: "no-store",
      redirect: "error",
    });
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

/** Параметры панели → параметры Python-демона (строгие модели, extra=forbid). */
/** Целое из числа или десятичной строки — как `needId`/`paramNumber` встроенного ядра. */
function integerFrom(value: unknown, name: string): number {
  const num = typeof value === "number" ? value : typeof value === "string" && value.trim() !== "" ? Number(value) : NaN;
  if (!Number.isInteger(num)) throw new RpcError(RPC_CODES.INVALID_PARAMS, `${name}: целое число`);
  return num;
}

function reminderId(value: unknown): number {
  const id = integerFrom(value, "id");
  if (id <= 0) throw new RpcError(RPC_CODES.INVALID_PARAMS, "id: положительное целое");
  return id;
}

function stringId(value: unknown, name = "id"): string {
  if (typeof value !== "string" || value === "") {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `${name}: непустая строка`);
  }
  return value;
}

function optionalInt(value: unknown, name: string, out: Record<string, unknown>): void {
  if (value === undefined || value === null) return;
  out[name] = integerFrom(value, name);
}

function optionalString(value: unknown, name: string, out: Record<string, unknown>): void {
  if (value === undefined || value === null) return;
  if (typeof value !== "string") throw new RpcError(RPC_CODES.INVALID_PARAMS, `${name}: строка`);
  out[name] = value;
}

/** Параметры панели → параметры Python-демона (строгие модели, extra=forbid). */
export function adaptDaemonParams(
  method: string,
  params: Record<string, unknown>,
): Record<string, unknown> {
  if (!KNOWN_METHODS.has(method)) throw unsupportedMethod(method);
  switch (method) {
    case "reminders.add": {
      for (const key of ["at", "in", "after"]) {
        const value = params[key];
        if (value !== undefined && value !== null && typeof value !== "string") {
          throw new RpcError(RPC_CODES.INVALID_PARAMS, `${key}: строка`);
        }
      }
      const out: Record<string, unknown> = { text: params.text };
      const at = typeof params.at === "string" ? params.at : null;
      const inRaw =
        typeof params.in === "string" ? params.in : typeof params.after === "string" ? params.after : null;
      if (at !== null) {
        const due = Date.parse(at);
        // Встроенное ядро отклоняет прошедшее время; Python-демон сам этого не делает.
        if (Number.isFinite(due) && due < Date.now()) {
          throw new RpcError(RPC_CODES.INVALID_PARAMS, "at: время срабатывания не в прошлом");
        }
        out.at = at;
      }
      if (inRaw !== null) out.in = inRaw;
      return out;
    }
    case "reminders.list": {
      const status = params.status;
      if (status === undefined || status === null || status === "all") return {};
      if (status === "pending" || status === "notified" || status === "done" || status === "cancelled") {
        return { status };
      }
      // limit и search Python-демон не принимает: limit режем после ответа, search фильтруем локально
      throw new RpcError(RPC_CODES.INVALID_PARAMS, "status: pending | notified | done | cancelled | all");
    }
    case "reminders.done":
    case "reminders.cancel":
      return { id: reminderId(params.id) };
    case "reminders.snooze": {
      const rawMinutes = params.minutes ?? params.after ?? 5;
      return { id: reminderId(params.id), minutes: integerFrom(rawMinutes, "minutes") };
    }
    case "system.status":
    case "doctor":
    case "config.reload":
    case "config.get":
    case "monitors.list":
    case "rules.list":
    case "jobs.list":
    case "housekeeping.run":
    case "system.methods":
    case "system.paths":
    case "system.api_token":
    case "llm.status":
      return {};
    case "monitors.get":
    case "rules.enable":
    case "rules.disable":
    case "jobs.get":
    case "jobs.run":
      return { id: stringId(params.id) };
    case "runs.get":
      return { id: stringId(params.id) };
    case "runs.list": {
      const out: Record<string, unknown> = {};
      optionalInt(params.limit, "limit", out);
      optionalString(params.def_type, "def_type", out);
      optionalString(params.def_id, "def_id", out);
      return out;
    }
    case "outbox.list": {
      const out: Record<string, unknown> = {};
      optionalString(params.status, "status", out);
      optionalInt(params.limit, "limit", out);
      return out;
    }
    case "outbox.retry":
      return { id: reminderId(params.id) };
    case "audit.tail": {
      const out: Record<string, unknown> = {};
      optionalInt(params.limit, "limit", out);
      return out;
    }
    case "audit.list": {
      const out: Record<string, unknown> = {};
      optionalInt(params.limit, "limit", out);
      optionalString(params.action, "action", out);
      optionalString(params.actor, "actor", out);
      optionalString(params.search, "search", out);
      optionalInt(params.reminder_id, "reminder_id", out);
      return out;
    }
    case "config.apply": {
      const doc = params.policy ?? params;
      if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "policy: объект документа");
      }
      return { policy: doc };
    }
    case "system.fault": {
      const channel = params.channel;
      if (channel !== "desktop" && channel !== "telegram") {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "channel: desktop | telegram");
      }
      return { channel, enabled: Boolean(params.enabled) };
    }
    case "system.simulate": {
      const kind = params.kind;
      if (kind !== "missed_reminders" && kind !== "clock_jump") {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "kind: missed_reminders | clock_jump");
      }
      const out: Record<string, unknown> = { kind };
      optionalInt(params.count, "count", out);
      optionalInt(params.seconds, "seconds", out);
      return out;
    }
    case "system.alert": {
      if (typeof params.text !== "string" || params.text === "") {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "text: непустая строка");
      }
      const severity = params.severity === undefined || params.severity === null ? "info" : params.severity;
      if (severity !== "info" && severity !== "warning" && severity !== "critical") {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "severity: info | warning | critical");
      }
      return { text: params.text, severity };
    }
    case "llm.ask": {
      if (typeof params.text !== "string" || params.text === "") {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "text: непустая строка");
      }
      const out: Record<string, unknown> = { text: params.text };
      optionalInt(params.chat_id, "chat_id", out);
      return out;
    }
    case "llm.propose_config": {
      const target = params.target;
      if (target !== "policy" && target !== "monitors" && target !== "rules" && target !== "jobs") {
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "target: policy | monitors | rules | jobs");
      }
      const out: Record<string, unknown> = { target, document: params.document };
      optionalInt(params.chat_id, "chat_id", out);
      return out;
    }
    default:
      throw unsupportedMethod(method);
  }
}

interface PythonReminder {
  id?: unknown;
  text?: unknown;
  due_at?: unknown;
  status?: unknown;
  created_by?: unknown;
  misfire?: unknown;
  snooze_count?: unknown;
}

function toReminder(raw: unknown): Reminder {
  const r = (raw && typeof raw === "object" ? raw : {}) as PythonReminder;
  return {
    id: Number(r.id ?? 0),
    text: String(r.text ?? ""),
    dueAt: String(r.due_at ?? ""),
    // Python-демон не отдаёт created_at/notified_at/generation в _shown (api.py)
    createdAt: "",
    createdBy: String(r.created_by ?? "user"),
    status: (r.status as ReminderStatus) ?? "pending",
    misfire: Boolean(r.misfire),
    snoozeCount: Number(r.snooze_count ?? 0),
    notifiedAt: null,
    generation: 0,
  };
}

function parseHostPort(url: string | null): { bind: string; port: number } {
  if (!url) return { bind: "", port: 0 };
  try {
    const parsed = new URL(url);
    const port = Number(parsed.port || (parsed.protocol === "https:" ? 443 : 80));
    return { bind: parsed.hostname, port };
  } catch {
    return { bind: "", port: 0 };
  }
}

/** system.status Python-демона → снимок стенда (StatusSnapshot). */
export function adaptDaemonStatus(
  raw: unknown,
  endpoint: DaemonEndpoint,
  now: Date = new Date(),
): StatusSnapshot {
  const s = (raw && typeof raw === "object" ? raw : {}) as {
    version?: unknown;
    uptime_seconds?: unknown;
    config_hash?: unknown;
    counts?: Record<string, unknown>;
    channels?: Record<string, unknown>;
    outbox_dead?: unknown;
    outbox_sent?: unknown;
    faults?: Record<string, unknown>;
  };
  const uptimeRaw = Number(s.uptime_seconds ?? 0);
  const uptime = Number.isFinite(uptimeRaw) ? Math.max(0, Math.round(uptimeRaw)) : 0;
  const pending = Number(s.counts?.pending_reminders ?? 0) || 0;
  const notified = Number(s.counts?.notified_reminders ?? 0) || 0;
  const outboxPending = Number(s.counts?.outbox_pending ?? 0) || 0;
  const desktop = Boolean(s.channels?.desktop);
  const telegram = Boolean(s.channels?.telegram);
  const enabled = [desktop ? "desktop" : null, telegram ? "telegram" : null].filter(
    (c): c is string => Boolean(c),
  );
  const { bind, port } = parseHostPort(endpoint.url);
  const reachable = endpoint.reachable;
  return {
    version: String(s.version ?? "0.1.0"),
    mode: "daemon",
    daemon_transport: endpoint.transport,
    worker: "python-daemon",
    // Состоянием владеет один Python-демон; lease стенда в этом режиме не участвует.
    lease_held: true,
    started_at: formatUtc(new Date(now.getTime() - uptime * 1000)),
    uptime_seconds: uptime,
    storage: {
      kind: "sqlite",
      note: "состояние хранит Python-демон (SQLite); встроенное хранилище TS-ядра в этом режиме не используется",
      schema_version: 0,
      tables: 0,
      expected_tables: EXPECTED_TABLES.length,
    },
    scheduler: { ticks: 0, last_tick_at: null, tick_age_seconds: null, last_housekeeping_at: null },
    counts: {
      reminders: { pending, notified, done: 0, cancelled: 0, total: pending + notified },
      outbox: {
        pending: outboxPending,
        sent: Number(s.outbox_sent ?? s.counts?.outbox_sent ?? 0) || 0,
        dead: Number(s.outbox_dead ?? s.counts?.outbox_dead ?? 0) || 0,
        total:
          outboxPending +
          (Number(s.outbox_sent ?? s.counts?.outbox_sent ?? 0) || 0) +
          (Number(s.outbox_dead ?? s.counts?.outbox_dead ?? 0) || 0),
      },
    },
    channels: {
      desktop,
      telegram,
      enabled,
      text_limit: TEXT_LIMIT,
      effective_text_limit: TEXT_LIMIT,
    },
    config: { hash: String(s.config_hash ?? ""), error: null },
    http: {
      enabled: Boolean(endpoint.url),
      bind,
      port,
      allowed_cidrs: [],
      max_failed_auth: 0,
      auth_window_seconds: 0,
    },
    socket: {
      path: endpoint.socketPath,
      reachable: endpoint.socketPath ? Boolean(endpoint.reachable) : null,
      env_required: Boolean(process.env.ASSISTANTD_WEB_TOKEN),
    },
    rpc: {
      url: endpoint.transport === "http" ? endpoint.url : null,
      reachable: endpoint.transport === "http" ? reachable : null,
      token_configured: endpoint.transport === "http" ? Boolean(endpoint.token) : false,
      error: endpoint.error ?? null,
    },
    faults: { desktop: Boolean(s.faults?.desktop), telegram: Boolean(s.faults?.telegram) },
  };
}

/** Снимок режима демона, когда демон не ответил: панель знает, куда ходила и почему пусто. */
export function daemonFallbackStatus(endpoint: DaemonEndpoint, error: string): StatusSnapshot {
  const base = adaptDaemonStatus({}, { ...endpoint, reachable: false });
  return {
    ...base,
    storage: {
      ...base.storage,
      note: `Python-демон недоступен: ${error}`,
    },
    socket: { ...base.socket, reachable: endpoint.socketPath ? false : null },
    rpc: { ...base.rpc, reachable: endpoint.transport === "http" ? false : null },
  };
}

/** Снимок режима демона до проверки ASSISTANTD_WEB_TOKEN: только транспорт, без данных демона (fail-closed). */
export function daemonLockedStatus(endpoint: DaemonEndpoint): StatusSnapshot {
  const base = adaptDaemonStatus({}, endpoint);
  return {
    ...base,
    worker: "locked",
    storage: {
      ...base.storage,
      note: "режим демона: введите ASSISTANTD_WEB_TOKEN в разделе «Конфиг», чтобы увидеть состояние демона",
    },
  };
}

interface PythonOutbox {
  id?: unknown;
  channel?: unknown;
  payload?: { text?: unknown; severity?: unknown } | null;
  dedup_key?: unknown;
  status?: unknown;
  attempts?: unknown;
  next_attempt_at?: unknown;
  last_error?: unknown;
  created_at?: unknown;
  sent_at?: unknown;
}

function toOutboxRow(raw: unknown) {
  const r = (raw && typeof raw === "object" ? raw : {}) as PythonOutbox;
  const payload = r.payload && typeof r.payload === "object" ? r.payload : {};
  return {
    id: Number(r.id ?? 0),
    channel: String(r.channel ?? "desktop"),
    reminderId: null,
    generation: null,
    dedupKey: typeof r.dedup_key === "string" ? r.dedup_key : null,
    payload: {
      text: String(payload.text ?? ""),
      severity: String(payload.severity ?? "info"),
    },
    status: (r.status as "pending" | "sent" | "dead") ?? "pending",
    attempts: Number(r.attempts ?? 0),
    nextAttemptAt: String(r.next_attempt_at ?? ""),
    lastError: typeof r.last_error === "string" ? r.last_error : null,
    createdAt: String(r.created_at ?? ""),
    sentAt: typeof r.sent_at === "string" ? r.sent_at : null,
  };
}

interface PythonAudit {
  id?: unknown;
  ts?: unknown;
  actor?: unknown;
  actor_id?: unknown;
  action?: unknown;
  target?: unknown;
  args?: unknown;
  result?: unknown;
  detail?: unknown;
}

function toAuditRow(raw: unknown) {
  const r = (raw && typeof raw === "object" ? raw : {}) as PythonAudit;
  const action = String(r.action ?? "");
  const targetNum = Number(r.target);
  return {
    id: Number(r.id ?? 0),
    ts: String(r.ts ?? ""),
    actor: String(r.actor ?? ""),
    actorId: typeof r.actor_id === "string" ? r.actor_id : null,
    action,
    target: typeof r.target === "string" ? r.target : null,
    argsRedacted: r.args ?? {},
    result: String(r.result ?? ""),
    detail: typeof r.detail === "string" ? r.detail : null,
    reminderId:
      action.startsWith("reminders.") && Number.isInteger(targetNum) && targetNum > 0 ? targetNum : null,
  };
}

function adaptDaemonResult(
  method: string,
  result: unknown,
  originalParams: Record<string, unknown>,
  endpoint: DaemonEndpoint,
  now: Date,
): unknown {
  switch (method) {
    case "reminders.list": {
      const list = Array.isArray(result) ? result.map(toReminder) : [];
      const q = typeof originalParams.search === "string" ? originalParams.search.trim().toLowerCase() : "";
      const filtered = q
        ? list.filter((r) => r.text.toLowerCase().includes(q) || String(r.id) === q)
        : list;
      const limit =
        typeof originalParams.limit === "number" && originalParams.limit > 0
          ? Math.floor(originalParams.limit)
          : null;
      return limit !== null ? filtered.slice(0, limit) : filtered;
    }
    case "reminders.add":
      return toReminder(result);
    case "reminders.done":
    case "reminders.cancel":
    case "reminders.snooze":
      return result;
    case "outbox.list":
      return Array.isArray(result) ? result.map(toOutboxRow) : [];
    case "outbox.retry":
      return toOutboxRow(result);
    case "audit.list":
    case "audit.tail":
      return Array.isArray(result) ? result.map(toAuditRow) : [];
    case "config.get":
      return result;
    case "config.apply": {
      const r = (result && typeof result === "object" ? result : {}) as {
        hash?: unknown;
        config_hash?: unknown;
        reloaded?: unknown;
        policy?: unknown;
      };
      const hash = typeof r.hash === "string" ? r.hash : typeof r.config_hash === "string" ? r.config_hash : "";
      return { hash, config_hash: hash, reloaded: Boolean(r.reloaded ?? true), policy: r.policy };
    }
    case "monitors.list":
    case "monitors.get":
    case "rules.list":
    case "rules.enable":
    case "rules.disable":
    case "runs.list":
    case "runs.get":
    case "jobs.list":
    case "jobs.get":
    case "jobs.run":
    case "housekeeping.run":
    case "system.fault":
    case "system.simulate":
    case "system.alert":
    case "system.methods":
    case "system.paths":
    case "system.api_token":
    case "llm.status":
    case "llm.ask":
    case "llm.propose_config":
      return result;
    case "doctor": {
      const obj = result && typeof result === "object" ? (result as { checks?: unknown }) : null;
      const checks = obj && Array.isArray(obj.checks) ? obj.checks : Array.isArray(result) ? result : null;
      if (!checks) throw new RpcError(RPC_CODES.INTERNAL_ERROR, "неожиданный ответ doctor от демона");
      return checks;
    }
    case "system.status":
      // system.status только что ответил — значит, транспорт доступен
      return adaptDaemonStatus(result, { ...endpoint, reachable: true }, now);
    case "config.reload": {
      const r = (result && typeof result === "object" ? result : {}) as {
        reloaded?: unknown;
        config_hash?: unknown;
      };
      const hash = typeof r.config_hash === "string" ? r.config_hash : "";
      return { reloaded: Boolean(r.reloaded), config_hash: hash, hash };
    }
    default:
      throw unsupportedMethod(method);
  }
}

function isDaemonReply(err: unknown): err is RpcError {
  return (
    err instanceof RpcError &&
    typeof err.data === "object" &&
    err.data !== null &&
    (err.data as { daemon_reply?: unknown }).daemon_reply === true
  );
}

/**
 * Коды Python-демона и стенда различаются для -32002/-32003: у Python это
 * APP_ERR_INVALID_STATE и APP_ERR_CONFIG. Код сохраняем, но даём панели
 * правильную подпись (data.label) и не тащим служебную метку наружу.
 */
function fromDaemonReply(method: string, err: RpcError): RpcError {
  const invalidState = new Set([
    "reminders.done",
    "reminders.snooze",
    "reminders.cancel",
    "outbox.retry",
    "jobs.run",
    "llm.propose_config",
  ]);
  if (err.code === -32002 && invalidState.has(method)) {
    return new RpcError(err.code, err.message, { label: "INVALID_STATE" });
  }
  if (err.code === -32003 && (method === "config.reload" || method === "config.apply" || method === "llm.ask")) {
    return new RpcError(err.code, err.message, { label: "CONFIG_ERROR" });
  }
  return new RpcError(err.code, err.message);
}

/** Один вызов Python-демона через выбранный транспорт, с адаптацией параметров и ответа. */
export async function daemonCall(
  endpoint: DaemonEndpoint,
  request: DaemonRequest,
  now: Date = new Date(),
): Promise<unknown> {
  const method = request.method;
  const adapted = adaptDaemonParams(method, request.params ?? {});
  const outgoing: DaemonRequest = { ...request, params: adapted };
  let result: unknown;
  try {
    if (endpoint.transport === "http") {
      if (endpoint.error) throw new RpcError(RPC_CODES.UNAVAILABLE, endpoint.error);
      if (!endpoint.url) throw new RpcError(RPC_CODES.UNAVAILABLE, "ASSISTANTD_RPC_URL не задан");
      result = await httpRpcCall(endpoint.url, endpoint.token, outgoing);
    } else {
      if (!endpoint.socketPath) throw new RpcError(RPC_CODES.UNAVAILABLE, "ASSISTANTD_SOCKET не задан");
      result = await socketCall(endpoint.socketPath, outgoing);
    }
  } catch (err) {
    if (isDaemonReply(err)) throw fromDaemonReply(method, err);
    throw err;
  }
  return adaptDaemonResult(method, result, request.params ?? {}, endpoint, now);
}

/** system.status демона как StatusSnapshot; при недоступности — снимок с причиной. */
export async function daemonStatus(endpoint: DaemonEndpoint, now: Date = new Date()): Promise<StatusSnapshot> {
  try {
    return (await daemonCall(endpoint, { jsonrpc: "2.0", id: "status", method: "system.status", params: {} }, now)) as StatusSnapshot;
  } catch (err) {
    return daemonFallbackStatus(endpoint, err instanceof Error ? err.message : String(err));
  }
}
