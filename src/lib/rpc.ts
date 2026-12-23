/**
 * JSON-RPC 2.0 (спека §10, план Tasks 8–9).
 *
 * Фикс замечания P0-1: разные классы ошибок получают разные коды,
 * а не единый -32602.
 */
import { TimeError } from "./timeutil";

export const RPC_CODES = {
  PARSE_ERROR: -32700,
  INVALID_REQUEST: -32600,
  METHOD_NOT_FOUND: -32601,
  INVALID_PARAMS: -32602,
  INTERNAL_ERROR: -32603,
  NOT_FOUND: -32001,
  POLICY_DENIED: -32002,
  UNAVAILABLE: -32003,
} as const;

export type RpcCode = (typeof RPC_CODES)[keyof typeof RPC_CODES];

export class RpcError extends Error {
  readonly code: number;
  readonly data?: unknown;

  constructor(code: number, message: string, data?: unknown) {
    super(message);
    this.name = "RpcError";
    this.code = code;
    this.data = data;
  }
}

export type JsonRpcId = string | number | null;

export interface JsonRpcRequest {
  jsonrpc: "2.0";
  id?: JsonRpcId;
  method: string;
  params?: Record<string, unknown>;
}

export interface JsonRpcErrorObject {
  code: number;
  message: string;
  data?: unknown;
}

export interface JsonRpcResponse {
  jsonrpc: "2.0";
  id: JsonRpcId;
  result?: unknown;
  error?: JsonRpcErrorObject;
}

export type Transport = "unix" | "http" | "inproc" | "telegram" | "internal";

export interface RpcContext {
  transport: Transport;
  actor: string;
  actorId?: string | null;
  /** true, если запрос пришёл извне (HTTP/сокет) — пишется в аудит вызова. */
  remote: boolean;
  /** Реальный адрес TCP-соединения (от доверенного сервера, не из X-Forwarded-For). */
  peerIp?: string | null;
}

export type RpcHandler = (
  params: Record<string, unknown>,
  ctx: RpcContext,
) => unknown | Promise<unknown>;

type Registration = {
  name: string;
  handler: RpcHandler;
  description?: string;
  mutating: boolean;
};

export function toRpcError(err: unknown): JsonRpcErrorObject {
  if (err instanceof RpcError) {
    return { code: err.code, message: err.message, ...(err.data !== undefined ? { data: err.data } : {}) };
  }
  if (err instanceof TimeError) {
    return { code: RPC_CODES.INVALID_PARAMS, message: err.message };
  }
  const message = err instanceof Error ? err.message : String(err);
  // Внутренние детали не должны утекать клиенту как traceback (план, Review Focus #2).
  return { code: RPC_CODES.INTERNAL_ERROR, message: `внутренняя ошибка ядра: ${redactText(message)}` };
}

const SECRET_KEY_RE = /(token|secret|password|passwd|api[_-]?key|authorization|cookie)/i;
const SECRET_VALUE_RE = /(?:bot)?\d{6,}:[A-Za-z0-9_-]{20,}|Bearer\s+\S+|[A-Za-z0-9_-]{32,}/g;

export const REDACTED = "[redacted]";

export function isSecretKey(key: string): boolean {
  return SECRET_KEY_RE.test(key);
}

/** Реакция на замечание P1-12 / требование спеки §11.2: секреты не попадают в аудит и логи. */
export function redactArgs<T>(value: T, depth = 0): unknown {
  if (depth > 6) return REDACTED;
  if (value === null || value === undefined) return value;
  if (typeof value === "string") return redactText(value);
  if (typeof value === "number" || typeof value === "boolean") return value;
  if (Array.isArray(value)) return value.map((v) => redactArgs(v, depth + 1));
  if (typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = isSecretKey(k) ? REDACTED : redactArgs(v, depth + 1);
    }
    return out;
  }
  return String(value);
}

export function redactText(text: string): string {
  const redacted = text.replace(SECRET_VALUE_RE, REDACTED);
  return redacted.length > 480 ? `${redacted.slice(0, 480)}…` : redacted;
}

export interface ValidatedRpcRequest {
  id: JsonRpcId;
  method: string;
  params: Record<string, unknown>;
  isNotification: boolean;
}

export type RpcValidation =
  | { ok: true; request: ValidatedRpcRequest }
  | { ok: false; id: JsonRpcId; isNotification: boolean; error: JsonRpcErrorObject };

/** Проверка формы запроса JSON-RPC 2.0 — общая для встроенного ядра и daemon-ветки dispatchRpc. */
export function validateRpcRequest(payload: unknown): RpcValidation {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
    return {
      ok: false,
      id: null,
      isNotification: false,
      error: { code: RPC_CODES.INVALID_REQUEST, message: "запрос должен быть объектом" },
    };
  }
  const req = payload as Record<string, unknown>;
  const id: JsonRpcId = typeof req.id === "number" || typeof req.id === "string" ? req.id : null;
  const isNotification = !("id" in req);
  const fail = (error: JsonRpcErrorObject): RpcValidation => ({ ok: false, id, isNotification, error });
  if (req.jsonrpc !== "2.0") {
    return fail({ code: RPC_CODES.INVALID_REQUEST, message: 'поле "jsonrpc" должно быть "2.0"' });
  }
  if (typeof req.method !== "string" || !req.method) {
    return fail({ code: RPC_CODES.INVALID_REQUEST, message: "method должен быть непустой строкой" });
  }
  const params = req.params;
  if (
    params !== undefined &&
    (typeof params !== "object" || params === null || Array.isArray(params))
  ) {
    return fail({ code: RPC_CODES.INVALID_PARAMS, message: "params должен быть объектом" });
  }
  return {
    ok: true,
    request: {
      id,
      method: req.method,
      params: (params ?? {}) as Record<string, unknown>,
      isNotification,
    },
  };
}

export class RpcDispatcher {
  private readonly methods = new Map<string, Registration>();

  register(name: string, handler: RpcHandler, opts: { mutating?: boolean; description?: string } = {}): void {
    this.methods.set(name, {
      name,
      handler,
      mutating: opts.mutating ?? false,
      description: opts.description,
    });
  }

  methods_(): Array<{ name: string; mutating: boolean; description?: string }> {
    return [...this.methods.values()].map((r) => ({
      name: r.name,
      mutating: r.mutating,
      description: r.description,
    }));
  }

  isMutating(method: string): boolean {
    return this.methods.get(method)?.mutating ?? true;
  }

  knows(method: string): boolean {
    return this.methods.has(method);
  }

  /** Вызов напрямую (внутри процесса). Бросает RpcError. */
  async call(method: string, params: Record<string, unknown>, ctx: RpcContext): Promise<unknown> {
    const reg = this.methods.get(method);
    if (!reg) throw new RpcError(RPC_CODES.METHOD_NOT_FOUND, `метод не найден: ${method}`);
    if (typeof params !== "object" || params === null || Array.isArray(params)) {
      throw new RpcError(RPC_CODES.INVALID_PARAMS, "params должен быть объектом");
    }
    return reg.handler(params, ctx);
  }

  /** Точка входа транспорта: принимает сырое тело, всегда возвращает ответ(ы) или null для уведомления. */
  async handleRaw(raw: string, ctx: RpcContext): Promise<JsonRpcResponse | JsonRpcResponse[] | null> {
    let parsed: unknown;
    try {
      parsed = JSON.parse(raw);
    } catch {
      return errorResponse(null, { code: RPC_CODES.PARSE_ERROR, message: "тело не является корректным JSON" });
    }
    if (Array.isArray(parsed)) {
      if (parsed.length === 0 || parsed.length > 32) {
        return errorResponse(null, {
          code: RPC_CODES.INVALID_REQUEST,
          message: "пакетный вызов должен содержать от 1 до 32 запросов",
        });
      }
      const responses = await Promise.all(parsed.map((item) => this.handleOne(item, ctx)));
      const filtered = responses.filter((r): r is JsonRpcResponse => r !== null);
      return filtered.length ? filtered : null;
    }
    return this.handleOne(parsed, ctx);
  }

  private async handleOne(
    payload: unknown,
    ctx: RpcContext,
  ): Promise<JsonRpcResponse | null> {
    const valid = validateRpcRequest(payload);
    if (!valid.ok) {
      return valid.isNotification ? null : errorResponse(valid.id, valid.error);
    }
    const { id, method, params, isNotification } = valid.request;
    const reg = this.methods.get(method);
    if (!reg) {
      return isNotification
        ? null
        : errorResponse(id, { code: RPC_CODES.METHOD_NOT_FOUND, message: `метод не найден: ${method}` });
    }
    try {
      const result = await reg.handler(params, ctx);
      if (isNotification) return null;
      return { jsonrpc: "2.0", id, result: result ?? null };
    } catch (err) {
      if (isNotification) return null;
      return errorResponse(id, toRpcError(err));
    }
  }
}

function errorResponse(id: JsonRpcId, error: JsonRpcErrorObject): JsonRpcResponse {
  return { jsonrpc: "2.0", id, error };
}

/* ---------- helpers для валидации параметров ---------- */

export function paramString(
  params: Record<string, unknown>,
  name: string,
  opts: { required?: boolean; maxLength?: number; minLength?: number } = {},
): string {
  const raw = params[name];
  if (raw === undefined || raw === null) {
    if (opts.required) throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» обязателен`);
    return "";
  }
  if (typeof raw !== "string") {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» должен быть строкой`);
  }
  const value = raw.trim();
  if (opts.maxLength !== undefined && value.length > opts.maxLength) {
    throw new RpcError(
      RPC_CODES.INVALID_PARAMS,
      `параметр «${name}» длиннее ${opts.maxLength} символов (получено ${value.length})`,
    );
  }
  if (opts.required && value.length < (opts.minLength ?? 1)) {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» не может быть пустым`);
  }
  return value;
}

export function paramNumber(
  params: Record<string, unknown>,
  name: string,
  opts: { required?: boolean; min?: number; max?: number } = {},
): number {
  const raw = params[name];
  if (raw === undefined || raw === null) {
    if (opts.required) throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» обязателен`);
    return NaN;
  }
  const value = typeof raw === "string" && raw.trim() !== "" ? Number(raw) : Number(raw);
  if (!Number.isFinite(value)) {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» должен быть числом`);
  }
  if (!Number.isInteger(value)) {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» должен быть целым числом`);
  }
  if (opts.min !== undefined && value < opts.min) {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» не меньше ${opts.min}`);
  }
  if (opts.max !== undefined && value > opts.max) {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» не больше ${opts.max}`);
  }
  return value;
}

export function paramOptionalString(
  params: Record<string, unknown>,
  name: string,
  maxLength = 256,
): string | null {
  const raw = params[name];
  if (raw === undefined || raw === null || raw === "") return null;
  if (typeof raw !== "string") {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» должен быть строкой`);
  }
  if (raw.length > maxLength) {
    throw new RpcError(RPC_CODES.INVALID_PARAMS, `параметр «${name}» длиннее ${maxLength} символов`);
  }
  return raw;
}
