import { RPC_CODES, RpcError, toRpcError, type JsonRpcResponse, type RpcContext } from "@/lib/rpc";
import { formatUtc } from "@/lib/timeutil";
import { getEngine } from "@/core/engine";
import { socketCall } from "@/core/socket";

export const MAX_BODY_BYTES = 64 * 1024;

export interface DispatchResult {
  status: number;
  body: JsonRpcResponse | JsonRpcResponse[] | null;
  headers?: Record<string, string>;
}

/**
 * Единая точка вызова: боевой демон (Unix-сокет) либо встроенное ядро стенда.
 * Панель и HTTP API идут через неё, чтобы не дублировать логику.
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
    if (!engine.socketPath) {
      return { status: 200, body: errorBody(list, new RpcError(RPC_CODES.UNAVAILABLE, "ASSISTANTD_SOCKET не задан")) };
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
    const responses: JsonRpcResponse[] = [];
    for (const item of list) {
      const req = item as { id?: string | number; method?: string; params?: Record<string, unknown> };
      if (typeof req?.method !== "string") {
        responses.push({
          jsonrpc: "2.0",
          id: req?.id ?? null,
          error: { code: RPC_CODES.INVALID_REQUEST, message: "method должен быть строкой" },
        });
        continue;
      }
      try {
        const result = await socketCall(engine.socketPath, {
          jsonrpc: "2.0",
          id: req.id ?? formatUtc(new Date()),
          method: req.method,
          params: req.params ?? {},
        });
        responses.push({ jsonrpc: "2.0", id: req.id ?? null, result });
      } catch (err) {
        responses.push({ jsonrpc: "2.0", id: req.id ?? null, error: toRpcError(err) });
      }
    }
    return { status: 200, body: Array.isArray(parsed) ? responses : responses[0] };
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
