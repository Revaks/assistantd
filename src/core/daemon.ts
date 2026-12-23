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
  /** Базовый URL демона (`http://127.0.0.1:8787`) либо полный (`.../rpc`). */
  url: string | null;
  token: string | null;
  socketPath: string | null;
  reachable: boolean | null;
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
  "config.reload",
  "doctor",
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
  const path = parsed.pathname.replace(/\/+$/, "");
  if (path === "") parsed.pathname = "/rpc";
  else if (path.endsWith("/rpc")) parsed.pathname = path;
  else return null;
  parsed.search = "";
  parsed.hash = "";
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
      "ASSISTANTD_RPC_URL должен быть http(s)-URL демона, например http://127.0.0.1:8787",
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
    const reason = err instanceof Error ? err.message : String(err);
    throw new RpcError(RPC_CODES.UNAVAILABLE, `HTTP API демона недоступен: ${reason}`);
  } finally {
    clearTimeout(timer);
  }
  if (status < 200 || status >= 300) throw httpStatusError(status, retryAfter);

  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    throw new RpcError(
      RPC_CODES.INTERNAL_ERROR,
      `некорректный ответ демона: ${(err as Error).message}`,
    );
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new RpcError(RPC_CODES.INTERNAL_ERROR, "некорректный ответ демона: ожидался объект JSON-RPC");
  }
  const envelope = parsed as { result?: unknown; error?: { code?: unknown; message?: unknown } };
  if (envelope.error !== undefined && envelope.error !== null) {
    const code = typeof envelope.error.code === "number" ? envelope.error.code : RPC_CODES.INTERNAL_ERROR;
    const message =
      typeof envelope.error.message === "string" ? envelope.error.message : "ошибка демона";
    throw new RpcError(code, message);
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
export function adaptDaemonParams(
  method: string,
  params: Record<string, unknown>,
): Record<string, unknown> {
  if (!KNOWN_METHODS.has(method)) throw unsupportedMethod(method);
  switch (method) {
    case "reminders.add": {
      const out: Record<string, unknown> = { text: params.text };
      const at = typeof params.at === "string" ? params.at : null;
      const inRaw =
        typeof params.in === "string" ? params.in : typeof params.after === "string" ? params.after : null;
      if (at !== null) out.at = at;
      if (inRaw !== null) out.in = inRaw;
      return out;
    }
    case "reminders.list": {
      const out: Record<string, unknown> = {};
      const status = params.status;
      if (status === "pending" || status === "notified" || status === "done" || status === "cancelled") {
        out.status = status;
      }
      // limit и search Python-демон не принимает: limit режем после ответа, search фильтруем локально
      return out;
    }
    case "reminders.done":
    case "reminders.cancel":
      return { id: params.id };
    case "reminders.snooze":
      return { id: params.id, minutes: params.minutes };
    case "system.status":
    case "doctor":
    case "config.reload":
      return {};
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
      outbox: { pending: outboxPending, sent: 0, dead: 0, total: outboxPending },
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
      url: endpoint.url,
      reachable,
      token_configured: Boolean(endpoint.token),
    },
    faults: { desktop: false, telegram: false },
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
    rpc: { ...base.rpc, reachable: false },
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
  if (endpoint.transport === "http") {
    if (!endpoint.url) throw new RpcError(RPC_CODES.UNAVAILABLE, "ASSISTANTD_RPC_URL не задан");
    result = await httpRpcCall(endpoint.url, endpoint.token, outgoing);
  } else {
    if (!endpoint.socketPath) throw new RpcError(RPC_CODES.UNAVAILABLE, "ASSISTANTD_SOCKET не задан");
    result = await socketCall(endpoint.socketPath, outgoing);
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
