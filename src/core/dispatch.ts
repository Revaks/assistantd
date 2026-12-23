import { RPC_CODES, RpcError, toRpcError, type JsonRpcResponse, type RpcContext } from "@/lib/rpc";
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
        if (req.method === "system.selftest") {
          // Самопроверка TS-ядра панели не трогает состояние демона и остаётся локальной.
          const single = await engine.handleRaw(
            JSON.stringify({ jsonrpc: "2.0", id: req.id ?? null, method: req.method, params: req.params ?? {} }),
            ctx,
          );
          if (single && !Array.isArray(single)) responses.push(single);
          else
            responses.push({
              jsonrpc: "2.0",
              id: req.id ?? null,
              error: { code: RPC_CODES.INTERNAL_ERROR, message: "некорректный ответ самопроверки" },
            });
          continue;
        }
        const result = await daemonCall(endpoint, {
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
