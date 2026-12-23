import { RPC_CODES, RpcError, toRpcError, validateRpcRequest, type JsonRpcResponse, type RpcContext } from "@/lib/rpc";
import { formatUtc } from "@/lib/timeutil";
import { getEngine } from "@/core/engine";
import { daemonCall } from "@/core/daemon";

export const MAX_BODY_BYTES = 64 * 1024;

export interface DispatchResult {
  status: number;
  body: JsonRpcResponse | JsonRpcResponse[] | null;
  headers?: Record<string, string>;
}

/**
 * Единая точка вызова: боевой Python-демон (HTTP JSON-RPC, fallback — Unix-сокет)
 * либо встроенное ядро стенда. Панель и HTTP API идут через неё, чтобы не
 * дублировать логику.
 */
export async function dispatchRpc(
  raw: string,
  ctx: RpcContext,
  webToken: string | null,
): Promise<DispatchResult> {
  const engine = await getEngine();

  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {
      status: 200,
      body: {
        jsonrpc: "2.0",
        id: null,
        error: { code: RPC_CODES.PARSE_ERROR, message: "тело не является корректным JSON" },
      },
    };
  }
  const list = Array.isArray(parsed) ? parsed : [parsed];

  if (engine.mode === "daemon") {
    const endpoint = engine.daemonEndpoint();
    if (!endpoint) {
      return {
        status: 200,
        body: errorBody(
          list,
          new RpcError(RPC_CODES.UNAVAILABLE, "режим демона без транспорта: задайте ASSISTANTD_RPC_URL или ASSISTANTD_SOCKET"),
        ),
      };
    }
    // Панель (/api/control) обязана предъявить ASSISTANTD_WEB_TOKEN; fail-closed:
    // если секрет не настроен, verifyWebToken возвращает false и доступ отклоняется.
    // HTTP API (/api/rpc) уже проверен по bearer-токену, ему web-токен не нужен.
    if (ctx.transport !== "http" && !engine.verifyWebToken(webToken ?? "")) {
      return {
        status: 401,
        body: errorBody(
          list,
          new RpcError(RPC_CODES.POLICY_DENIED, "токен веб-панели не настроен или не принят"),
        ),
      };
    }
    if (Array.isArray(parsed) && (parsed.length === 0 || parsed.length > 32)) {
      return {
        status: 200,
        body: {
          jsonrpc: "2.0",
          id: null,
          error: { code: RPC_CODES.INVALID_REQUEST, message: "пакетный вызов должен содержать от 1 до 32 запросов" },
        },
      };
    }
    const responses: JsonRpcResponse[] = [];
    for (const item of list) {
      const valid = validateRpcRequest(item);
      if (!valid.ok) {
        if (!valid.isNotification) {
          responses.push({ jsonrpc: "2.0", id: valid.id, error: valid.error });
        }
        continue;
      }
      const { id, method, params, isNotification } = valid.request;
      try {
        if (method === "system.selftest") {
          // Самопроверка TS-ядра панели не трогает состояние демона и остаётся локальной.
          const body = isNotification
            ? { jsonrpc: "2.0", method, params }
            : { jsonrpc: "2.0", id, method, params };
          const single = await engine.handleRaw(JSON.stringify(body), ctx);
          if (single && !Array.isArray(single)) responses.push(single);
          else if (!isNotification) {
            responses.push({
              jsonrpc: "2.0",
              id,
              error: { code: RPC_CODES.INTERNAL_ERROR, message: "некорректный ответ самопроверки" },
            });
          }
          continue;
        }
        const result = await daemonCall(endpoint, {
          jsonrpc: "2.0",
          id: id ?? formatUtc(new Date()),
          method,
          params,
        });
        if (!isNotification) responses.push({ jsonrpc: "2.0", id, result });
      } catch (err) {
        if (!isNotification) responses.push({ jsonrpc: "2.0", id, error: toRpcError(err) });
      }
    }
    if (Array.isArray(parsed)) return { status: 200, body: responses.length ? responses : null };
    return { status: 200, body: responses.length ? responses[0] : null };
  }

  const response = await engine.handleRaw(raw, ctx);
  return { status: 200, body: response };
}

function errorBody(list: unknown[], err: RpcError): JsonRpcResponse {
  return {
    jsonrpc: "2.0",
    id: ((list[0] as { id?: string | number } | undefined)?.id ?? null) as string | number | null,
    error: { code: err.code, message: err.message },
  };
}

export async function readBody(request: Request): Promise<{ raw: string; error?: DispatchResult }> {
  const length = Number(request.headers.get("content-length") ?? "0");
  if (length > MAX_BODY_BYTES) {
    return {
      raw: "",
      error: {
        status: 413,
        body: {
          jsonrpc: "2.0",
          id: null,
          error: { code: RPC_CODES.INVALID_REQUEST, message: `тело больше ${MAX_BODY_BYTES} байт` },
        },
      },
    };
  }
  const raw = await request.text();
  if (Buffer.byteLength(raw, "utf8") > MAX_BODY_BYTES) {
    return {
      raw: "",
      error: {
        status: 413,
        body: {
          jsonrpc: "2.0",
          id: null,
          error: { code: RPC_CODES.INVALID_REQUEST, message: `тело больше ${MAX_BODY_BYTES} байт` },
        },
      },
    };
  }
  return { raw };
}
