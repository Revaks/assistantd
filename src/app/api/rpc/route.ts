import { ipInCidr } from "@/core/policy";
import { requestPeerIp } from "@/lib/peer";
import { getEngine } from "@/core/engine";
import { dispatchRpc, readBody } from "@/core/dispatch";
import { blocked, consume, resetBucket } from "@/lib/rateLimit";
import { RPC_CODES, redactArgs } from "@/lib/rpc";
import type { JsonRpcResponse } from "@/lib/rpc";

export const dynamic = "force-dynamic";

/**
 * Опциональный сетевой HTTP JSON-RPC 2.0 (спека §10.5).
 *
 * Отличия от прежней панели (фикс P1-12): bearer-токен с проверкой за
 * константное время, allowlist CIDR, лимит неудачных попыток с 429,
 * ограничение размера тела и аудит каждого вызова.
 */

function rpcError(
  id: JsonRpcResponse["id"],
  code: number,
  message: string,
  status = 200,
): Response {
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (status === 401) headers["www-authenticate"] = 'Bearer realm="assistantd"';
  return new Response(
    JSON.stringify({ jsonrpc: "2.0", id, error: { code, message } } satisfies JsonRpcResponse),
    { status, headers },
  );
}

export async function POST(request: Request): Promise<Response> {
  const engine = await getEngine();
  const http = engine.policy.network.http;
  const ip = requestPeerIp(request);

  if (!http.enabled) {
    return new Response(
      JSON.stringify({
        jsonrpc: "2.0",
        id: null,
        error: { code: RPC_CODES.UNAVAILABLE, message: "HTTP API выключён в policy (network.http.enabled)" },
      }),
      { status: 503, headers: { "content-type": "application/json" } },
    );
  }

  const failureKey = `auth:${ip}`;
  const windowMs = http.auth_window_seconds * 1000;
  const isBlocked = blocked(failureKey, http.max_failed_auth);
  if (isBlocked.blocked) {
    await engine.audit.write({
      actor: "system",
      actorId: ip,
      action: "http.rate_limited",
      result: "denied",
      detail: `429 для ${ip}`,
    });
    return new Response(
      JSON.stringify({
        jsonrpc: "2.0",
        id: null,
        error: { code: RPC_CODES.POLICY_DENIED, message: "слишком много неудачных попыток, повторите позже" },
      }),
      {
        status: 429,
        headers: { "content-type": "application/json", "retry-after": String(isBlocked.retryAfterSeconds) },
      },
    );
  }

  if (!http.allowed_cidrs.some((cidr) => ipInCidr(ip, cidr))) {
    await engine.audit.write({
      actor: "system",
      actorId: ip,
      action: "http.cidr_denied",
      result: "denied",
      detail: `${ip} вне allowed_cidrs`,
    });
    return new Response(
      JSON.stringify({
        jsonrpc: "2.0",
        id: null,
        error: { code: RPC_CODES.POLICY_DENIED, message: "адрес вне allowlist CIDR" },
      }),
      { status: 403, headers: { "content-type": "application/json" } },
    );
  }

  const header = request.headers.get("authorization") ?? "";
  const token = header.startsWith("Bearer ") ? header.slice(7).trim() : "";
  if (!token || !engine.verifyApiToken(token)) {
    consume(failureKey, http.max_failed_auth, windowMs);
    await engine.audit.write({
      actor: "system",
      actorId: ip,
      action: "http.auth_failed",
      result: "denied",
      // сам токен в аудит не пишется (спека §11.2)
      args: { authorization: header ? "[предоставлен]" : "[отсутствует]" },
      detail: `попыток за окно: ${http.max_failed_auth}`,
    });
    return rpcError(null, RPC_CODES.POLICY_DENIED, "требуется корректный bearer-токен", 401);
  }
  resetBucket(failureKey);

  const { raw, error } = await readBody(request);
  if (error) {
    return new Response(JSON.stringify(error.body), {
      status: error.status,
      headers: { "content-type": "application/json" },
    });
  }

  const result = await dispatchRpc(raw, {
    transport: "http",
    actor: "user",
    actorId: ip,
    peerIp: ip,
    remote: true,
  }, null);

  await auditRemoteCall(engine, raw, ip, result.body);

  return new Response(result.body === null ? "" : JSON.stringify(result.body), {
    status: result.status,
    headers: { "content-type": "application/json", ...result.headers },
  });
}

async function auditRemoteCall(
  engine: Awaited<ReturnType<typeof getEngine>>,
  raw: string,
  ip: string,
  body: JsonRpcResponse | JsonRpcResponse[] | null,
): Promise<void> {
  let request: { method?: string; params?: Record<string, unknown> } = {};
  try {
    const parsed = JSON.parse(raw);
    request = Array.isArray(parsed) ? parsed[0] : parsed;
  } catch {
    return;
  }
  if (typeof request?.method !== "string") return;
  const responses = Array.isArray(body) ? body : body ? [body] : [];
  const first = responses[0];
  const ok = !first?.error;
  await engine.audit.write({
    actor: "user",
    actorId: ip,
    action: `http.${request.method}`,
    target: first?.id !== null && first?.id !== undefined ? String(first.id) : null,
    args: redactArgs(request.params ?? {}),
    result: ok ? "ok" : "error",
    detail: ok ? null : first?.error?.message ?? null,
  });
}

export async function GET(): Promise<Response> {
  const engine = await getEngine();
  const http = engine.policy.network.http;
  return Response.json({
    name: "assistantd control API",
    version: "0.1.0",
    enabled: http.enabled,
    endpoint: "POST /api/rpc",
    auth: "Authorization: Bearer <token>",
    methods: engine.dispatcher.methods_(),
    allowed_cidrs: http.allowed_cidrs,
    example:
      `curl -s -X POST ${'"'}$ASSISTANT_ORIGIN/api/rpc${'"'} -H 'authorization: Bearer <token>' ` +
      `-d '{"jsonrpc":"2.0","id":1,"method":"reminders.add","params":{"text":"перерыв","in":"10m"}}'`,
  });
}
