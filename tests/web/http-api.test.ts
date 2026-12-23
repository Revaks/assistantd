import { afterAll, beforeEach, describe, expect, it } from "vitest";
import { POST } from "@/app/api/rpc/route";
import { getEngine, resetEngineForTests } from "@/core/engine";
import { PEER_IP_HEADER } from "@/lib/peer";
import { resetBucket } from "@/lib/rateLimit";

const STATUS_BODY = JSON.stringify({ jsonrpc: "2.0", id: 1, method: "system.status", params: {} });

// HTTP API включается только политикой; тесты ниже включают его во встроенном ядре в памяти
const HTTP_POLICY = {
  network: {
    http: {
      enabled: true,
      bind: "127.0.0.1",
      port: 8787,
      allowed_cidrs: ["127.0.0.0/8", "::1/128"],
      max_failed_auth: 3,
      auth_window_seconds: 60,
    },
  },
};

type RpcError = { code: number; message: string };
type RpcBody = { jsonrpc?: string; id?: unknown; result?: Record<string, unknown>; error?: RpcError };

async function enabledEngine() {
  const engine = await getEngine();
  // стенд в тестах всегда встроенный и в памяти: setup.ts изолирует DATABASE_URL и ASSISTANTD_*
  expect(engine.mode).toBe("embedded");
  expect(engine.storageKind).toBe("memory");
  await engine.applyPolicyDoc(HTTP_POLICY, { persist: false, actor: "test" });
  return engine;
}

function rpcRequest(opts: { peer?: string; token?: string | null; body?: string; headers?: Record<string, string> } = {}) {
  const headers: Record<string, string> = {
    "content-type": "application/json",
    [PEER_IP_HEADER]: opts.peer ?? "127.0.0.1",
    ...(opts.headers ?? {}),
  };
  if (opts.token) headers.authorization = `Bearer ${opts.token}`;
  return new Request("http://127.0.0.1:3000/api/rpc", { method: "POST", headers, body: opts.body ?? STATUS_BODY });
}

async function call(opts: Parameters<typeof rpcRequest>[0] = {}) {
  const response = await POST(rpcRequest(opts));
  const text = await response.text();
  const body = text ? (JSON.parse(text) as RpcBody) : null;
  return { status: response.status, headers: response.headers, text, body };
}

const PEERS = ["127.0.0.1", "127.0.0.2", "127.0.0.3", "127.0.0.4", "127.0.0.5", "10.1.2.3"];

describe("POST /api/rpc — HTTP JSON-RPC of the stand", () => {
  beforeEach(async () => {
    await resetEngineForTests(); // свежий движок в памяти на каждый тест: ни PostgreSQL, ни сети
    for (const ip of PEERS) resetBucket(`auth:${ip}`);
  });

  afterAll(async () => {
    await resetEngineForTests();
  });

  it("is switched off until the policy enables it", async () => {
    const res = await call({ token: "whatever" });
    expect(res.status).toBe(503);
    expect(res.body?.error?.code).toBe(-32003);
    expect(res.body?.error?.message).toContain("выключён");
  });

  it("answers with the result for a valid bearer token", async () => {
    const engine = await enabledEngine();
    const res = await call({ token: engine.apiToken });
    expect(res.status).toBe(200);
    expect(res.headers.get("content-type")).toBe("application/json");
    expect(res.body?.error).toBeUndefined();
    expect(res.body?.result?.version).toBe("0.1.0");
  });

  it("without a token it is 401 with WWW-Authenticate", async () => {
    await enabledEngine();
    const res = await call({});
    expect(res.status).toBe(401);
    expect(res.headers.get("www-authenticate")).toBe('Bearer realm="assistantd"');
    expect(res.body?.error?.code).toBe(-32002);
  });

  it("a wrong token is 401, never echoed, and leaves an audit row without the token", async () => {
    const engine = await enabledEngine();
    const wrong = "wrong-token-0123456789abcdef";
    const res = await call({ token: wrong });
    expect(res.status).toBe(401);
    expect(res.text).not.toContain(wrong);
    const rows = await engine.audit.list({ limit: 10 });
    const failed = rows.find((r) => r.action === "http.auth_failed");
    expect(failed).toBeDefined();
    expect(failed?.result).toBe("denied");
    expect(JSON.stringify(rows)).not.toContain(wrong);
  });

  it("a peer outside the allowed networks gets 403 even with a valid token", async () => {
    const engine = await enabledEngine();
    const res = await call({ peer: "10.1.2.3", token: engine.apiToken });
    expect(res.status).toBe(403);
    expect(res.body?.error?.code).toBe(-32002);
  });

  it("X-Forwarded-For and X-Real-IP are never believed: the connection decides", async () => {
    const engine = await enabledEngine();
    const spoofed = await call({
      peer: "10.1.2.3",
      token: engine.apiToken,
      headers: { "x-forwarded-for": "127.0.0.1", "x-real-ip": "127.0.0.1" },
    });
    expect(spoofed.status).toBe(403);
    const allowed = await call({
      peer: "127.0.0.2",
      token: engine.apiToken,
      headers: { "x-forwarded-for": "10.1.2.3", "x-real-ip": "10.1.2.3" },
    });
    expect(allowed.status).toBe(200);
  });

  it("after max_failed_auth failed tokens the peer is limited with 429 Retry-After", async () => {
    const engine = await enabledEngine();
    const peer = "127.0.0.3";
    for (let i = 0; i < 3; i += 1) {
      expect((await call({ peer, token: "bad" })).status).toBe(401);
    }
    const limited = await call({ peer, token: "bad" });
    expect(limited.status).toBe(429);
    const retryAfter = Number(limited.headers.get("retry-after"));
    expect(Number.isInteger(retryAfter)).toBe(true);
    expect(retryAfter).toBeLessThanOrEqual(60); // остаток окна в 60 с; на медленной машине он меньше
    expect(retryAfter).toBeGreaterThan(0);
    expect(limited.body?.error?.code).toBe(-32002);
    // the limiter is ahead of the token check: even the right token is refused for now
    expect((await call({ peer, token: engine.apiToken })).status).toBe(429);
    // and another peer is not affected
    expect((await call({ peer: "127.0.0.5", token: engine.apiToken })).status).toBe(200);
  });

  it("a body over 64 KiB is 413, the boundary itself is passed on", async () => {
    const engine = await enabledEngine();
    const over = await call({ peer: "127.0.0.4", token: engine.apiToken, body: "x".repeat(64 * 1024 + 1) });
    expect(over.status).toBe(413);
    expect(over.body?.error?.message).toContain(String(64 * 1024));
    const edge = await call({ peer: "127.0.0.4", token: engine.apiToken, body: "x".repeat(64 * 1024) });
    expect(edge.status).toBe(200); // read in full → then it is only "not JSON"
    expect(edge.body?.error?.code).toBe(-32700);
  });

  it("a declared Content-Length over the limit is refused before the body is read", async () => {
    const engine = await enabledEngine();
    const headers: Record<string, string> = {
      "content-type": "application/json",
      [PEER_IP_HEADER]: "127.0.0.4",
      authorization: `Bearer ${engine.apiToken}`,
      "content-length": String(64 * 1024 + 1), // заявлено больше лимита, а тело — маленькое
    };
    const response = await POST(new Request("http://127.0.0.1:3000/api/rpc", { method: "POST", headers }));
    expect(response.status).toBe(413);
    const body = (await response.json()) as RpcBody;
    expect(body.error?.message).toContain(String(64 * 1024));
  });

  it("a body that is not JSON is a JSON-RPC parse error, not a crash", async () => {
    const engine = await enabledEngine();
    const res = await call({ token: engine.apiToken, body: "{not json" });
    expect(res.status).toBe(200);
    expect(res.body?.error?.code).toBe(-32700);
  });
});
