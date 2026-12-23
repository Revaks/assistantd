import { ensureSession } from "@/lib/session";
import { getEngine } from "@/core/engine";
import { dispatchRpc, readBody } from "@/core/dispatch";
import { daemonStatus } from "@/core/daemon";
import { consume } from "@/lib/rateLimit";
import { isPanelPeerAllowed, requestPeerIp } from "@/lib/peer";

export const dynamic = "force-dynamic";

const PANEL_LIMIT = 300;
const PANEL_WINDOW_MS = 60_000;

/**
 * Транспорт панели: тот же JSON-RPC 2.0, но сессионный (cookie UUID),
 * а не bearer-токен сетевого API. Ответ всегда 200 + JSON-RPC-обёртка,
 * чтобы клиент видел точный код ошибки ядра.
 */
export async function POST(request: Request): Promise<Response> {
  const peerIp = requestPeerIp(request);
  if (!isPanelPeerAllowed(peerIp)) {
    return Response.json(
      {
        jsonrpc: "2.0",
        id: null,
        error: { code: -32002, message: "панель доступна только с loopback (см. ASSISTANTD_ALLOW_REMOTE_PANEL)" },
      },
      { status: 403 },
    );
  }
  const { sessionId } = await ensureSession();
  const engine = await getEngine();
  const verdict = consume(`panel:${sessionId}`, PANEL_LIMIT, PANEL_WINDOW_MS);
  if (!verdict.allowed) {
    return Response.json(
      {
        jsonrpc: "2.0",
        id: null,
        error: {
          code: -32002,
          message: `слишком много вызовов из панели, повторите через ${verdict.retryAfterSeconds} с`,
        },
      },
      { status: 429, headers: { "retry-after": String(verdict.retryAfterSeconds) } },
    );
  }

  const { raw, error } = await readBody(request);
  if (error) {
    return Response.json(error.body, { status: error.status });
  }

  const result = await dispatchRpc(
    raw,
    { transport: "inproc", actor: "user", actorId: sessionId, peerIp, remote: false },
    request.headers.get("x-assistantd-token"),
  );
  return Response.json(result.body, { status: result.status });
}

export async function GET(request: Request): Promise<Response> {
  const peerIp = requestPeerIp(request);
  if (!isPanelPeerAllowed(peerIp)) {
    return Response.json({ error: "панель доступна только с loopback" }, { status: 403 });
  }
  const { sessionId } = await ensureSession();
  const engine = await getEngine();
  // В режиме демона статус (counts/version/channels) берётся у самого Python-демона:
  // встроенное хранилище TS-ядра в этом режиме пустое.
  const status =
    engine.mode === "daemon"
      ? engine.daemonEndpoint()
        ? await daemonStatus(engine.daemonEndpoint()!)
        : await engine.status()
      : await engine.status();
  return Response.json({ ...(status as unknown as Record<string, unknown>), session_id: sessionId });
}
