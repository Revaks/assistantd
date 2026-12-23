import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import net from "node:net";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dispatchRpc } from "@/core/dispatch";
import { getEngine, resetEngineForTests } from "@/core/engine";
import { daemonStatus, httpRpcCall, rpcEndpointUrl } from "@/core/daemon";
import { RPC_CODES } from "@/lib/rpc";
import type { JsonRpcResponse, RpcContext } from "@/lib/rpc";

const TOKEN = "rpc-token-for-tests-0123456789abcdef";
const WEB_TOKEN = "web-token-for-tests-0123456789abcdef0123456789abcdef";

const PANEL: RpcContext = { transport: "inproc", actor: "user", actorId: "test-session", peerIp: "127.0.0.1", remote: false };

type Params = Record<string, unknown>;
type Reply = { status?: number; headers?: Record<string, string>; body?: unknown; rawBody?: string };

const PYTHON_REMINDERS = [
  { id: 1, text: "чай", due_at: "2026-12-24T10:00:00.000Z", status: "pending", created_by: "user", misfire: false, snooze_count: 0 },
  { id: 2, text: "кофе", due_at: "2026-12-24T11:00:00.000Z", status: "notified", created_by: "user", misfire: true, snooze_count: 2 },
];

const PYTHON_STATUS = {
  version: "0.1.0",
  uptime_seconds: 120,
  config_hash: "abc123",
  counts: { pending_reminders: 2, notified_reminders: 1, outbox_pending: 3, queued_runs: 0, active_alerts: 0 },
  channels: { desktop: true, telegram: false },
};

/** Локальный двойник Python-демона: POST /rpc, bearer-токен, OPTIONS → 405. */
class FakeDaemon {
  calls: Array<{ id: unknown; method: string; params: Params; authorization: string }> = [];
  override: ((id: unknown, method: string, params: Params) => Reply | undefined) | null = null;
  force: Reply | null = null;
  hang = false;
  url = "";
  private readonly server: Server;

  constructor(readonly token: string) {
    this.server = createServer((req, res) => {
      void this.handle(req, res);
    });
  }

  async start(): Promise<void> {
    await new Promise<void>((resolve) => this.server.listen(0, "127.0.0.1", resolve));
    const address = this.server.address() as AddressInfo;
    this.url = `http://127.0.0.1:${address.port}`;
  }

  async stop(): Promise<void> {
    if (!this.server.listening) return;
    await new Promise<void>((resolve) => {
      this.server.close(() => resolve());
      this.server.closeAllConnections?.();
    });
  }

  private async handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
    if (req.method !== "POST") {
      res.writeHead(405).end();
      return;
    }
    const chunks: Buffer[] = [];
    for await (const chunk of req) chunks.push(chunk as Buffer);
    if (this.hang) return; // ответа не будет: проверяется таймаут
    if (this.force) {
      res.writeHead(this.force.status ?? 500, { "content-type": "application/json", ...(this.force.headers ?? {}) });
      res.end(this.force.rawBody ?? JSON.stringify(this.force.body ?? null));
      return;
    }
    if (req.headers.authorization !== `Bearer ${this.token}`) {
      res.writeHead(401, { "content-type": "application/json" });
      res.end(JSON.stringify({ error: "unauthorized" }));
      return;
    }
    const request = JSON.parse(Buffer.concat(chunks).toString("utf8")) as {
      id: unknown;
      method: string;
      params?: Params;
    };
    const params = request.params ?? {};
    this.calls.push({ id: request.id, method: request.method, params, authorization: req.headers.authorization ?? "" });
    const custom = this.override?.(request.id, request.method, params);
    if (custom) {
      res.writeHead(custom.status ?? 200, { "content-type": "application/json", ...(custom.headers ?? {}) });
      res.end(custom.rawBody ?? JSON.stringify(custom.body ?? null));
      return;
    }
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ jsonrpc: "2.0", id: request.id, ...this.answer(request.method, params) }));
  }

  private answer(method: string, params: Params): { result?: unknown } | { error: { code: number; message: string } } {
    switch (method) {
      case "system.status":
        return { result: PYTHON_STATUS };
      case "reminders.list": {
        const status = params.status;
        return {
          result: typeof status === "string" ? PYTHON_REMINDERS.filter((r) => r.status === status) : PYTHON_REMINDERS,
        };
      }
      case "reminders.add":
        return {
          result: {
            id: 10,
            text: params.text,
            due_at: "2026-12-24T12:00:00.000Z",
            status: "pending",
            created_by: "user",
            misfire: false,
            snooze_count: 0,
          },
        };
      case "reminders.done":
      case "reminders.snooze":
      case "reminders.cancel":
        return { result: { ok: true } };
      case "doctor":
        return {
          result: {
            checks: [
              { name: "config", ok: true, detail: "hash=abc123" },
              { name: "database", ok: true, detail: "ok" },
            ],
          },
        };
      case "config.reload":
        return { result: { reloaded: true, config_hash: "newhash" } };
      default:
        return { error: { code: -32601, message: `Method not found: ${method}` } };
    }
  }
}

async function panelCall(
  method: string,
  params: Params = {},
  opts: { webToken?: string | null; raw?: string } = {},
): Promise<{ status: number; body: JsonRpcResponse | JsonRpcResponse[] | null }> {
  const raw = opts.raw ?? JSON.stringify({ jsonrpc: "2.0", id: 1, method, params });
  const token = opts.webToken === undefined ? WEB_TOKEN : opts.webToken;
  return dispatchRpc(raw, PANEL, token);
}

function single(body: JsonRpcResponse | JsonRpcResponse[] | null): JsonRpcResponse {
  expect(Array.isArray(body)).toBe(false);
  expect(body).not.toBeNull();
  return body as JsonRpcResponse;
}

describe("daemon mode over HTTP JSON-RPC", () => {
  let daemon: FakeDaemon;

  beforeEach(async () => {
    await resetEngineForTests();
    daemon = new FakeDaemon(TOKEN);
    await daemon.start();
    vi.stubEnv("ASSISTANTD_RPC_URL", daemon.url);
    vi.stubEnv("ASSISTANTD_RPC_TOKEN", TOKEN);
    vi.stubEnv("ASSISTANTD_WEB_TOKEN", WEB_TOKEN);
  });

  afterEach(async () => {
    await resetEngineForTests();
    await daemon.stop();
  });

  it("turns the engine to daemon mode on ASSISTANTD_RPC_URL and prefers it over the socket", async () => {
    const engine = await getEngine();
    expect(engine.mode).toBe("daemon");
    expect(engine.storageKind).toBe("memory");
    const endpoint = engine.daemonEndpoint();
    expect(endpoint?.transport).toBe("http");
    expect(endpoint?.url).toBe(daemon.url);
    expect(endpoint?.reachable).toBe(true); // OPTIONS-проба: сервер ответил 405, аутентификация не тратилась
    expect(daemon.calls).toHaveLength(0);
    const status = await engine.status();
    expect((status.rpc as { url: string }).url).toBe(daemon.url);
  });

  it("refuses a panel call without the web token before asking the daemon", async () => {
    const res = await panelCall("system.status", {}, { webToken: null });
    expect(res.status).toBe(401);
    expect(single(res.body).error?.code).toBe(RPC_CODES.POLICY_DENIED);
    expect(daemon.calls).toHaveLength(0);
  });

  it("reminders.list drops panel-only params, adapts rows and applies limit and search locally", async () => {
    const all = single((await panelCall("reminders.list", { status: "all", limit: 1, search: "" })).body);
    expect(daemon.calls[0]).toMatchObject({ method: "reminders.list", params: {} });
    const rows = all.result as Array<Record<string, unknown>>;
    expect(rows).toHaveLength(1);
    expect(rows[0]).toEqual({
      id: 1,
      text: "чай",
      dueAt: "2026-12-24T10:00:00.000Z",
      createdAt: "",
      createdBy: "user",
      status: "pending",
      misfire: false,
      snoozeCount: 0,
      notifiedAt: null,
      generation: 0,
    });

    const filtered = single((await panelCall("reminders.list", { status: "notified", limit: 60, search: "кофе" })).body);
    expect(daemon.calls[1]).toMatchObject({ method: "reminders.list", params: { status: "notified" } });
    const one = filtered.result as Array<Record<string, unknown>>;
    expect(one).toHaveLength(1);
    expect(one[0]).toMatchObject({ id: 2, text: "кофе", status: "notified", misfire: true, snoozeCount: 2 });
  });

  it("reminders.list filters by search over the daemon answer", async () => {
    const res = single((await panelCall("reminders.list", { status: "all", limit: 60, search: "чай" })).body);
    expect(daemon.calls[0].params).toEqual({});
    expect(res.result as Array<Record<string, unknown>>).toHaveLength(1);
    expect((res.result as Array<Record<string, unknown>>)[0].text).toBe("чай");
  });

  it("reminders.add maps after to in, sends only known fields and adapts the created reminder", async () => {
    const added = single((await panelCall("reminders.add", { text: "чай", after: "5m", bogus: 1 })).body);
    expect(daemon.calls[0]).toMatchObject({ method: "reminders.add", params: { text: "чай", in: "5m" } });
    expect(added.result).toMatchObject({ id: 10, text: "чай", dueAt: "2026-12-24T12:00:00.000Z", createdBy: "user" });

    single((await panelCall("reminders.add", { text: "кофе", at: "2026-12-24T12:00:00Z" })).body);
    expect(daemon.calls[1]).toMatchObject({ method: "reminders.add", params: { text: "кофе", at: "2026-12-24T12:00:00Z" } });
  });

  it("reminders done, snooze and cancel pass only id and minutes", async () => {
    await panelCall("reminders.done", { id: 1, extra: true });
    await panelCall("reminders.snooze", { id: 2, minutes: 15, after: 5 });
    await panelCall("reminders.cancel", { id: 3 });
    expect(daemon.calls.map((c) => [c.method, c.params])).toEqual([
      ["reminders.done", { id: 1 }],
      ["reminders.snooze", { id: 2, minutes: 15 }],
      ["reminders.cancel", { id: 3 }],
    ]);
  });

  it("system.status becomes the panel's StatusSnapshot", async () => {
    const res = single((await panelCall("system.status")).body);
    const status = res.result as Record<string, unknown>;
    expect(status).toMatchObject({
      version: "0.1.0",
      mode: "daemon",
      worker: "python-daemon",
      lease_held: true,
      uptime_seconds: 120,
      storage: { kind: "sqlite" },
      counts: {
        reminders: { pending: 2, notified: 1, done: 0, cancelled: 0, total: 3 },
        outbox: { pending: 3, sent: 0, dead: 0, total: 3 },
      },
      channels: { desktop: true, telegram: false, enabled: ["desktop"], text_limit: 4096, effective_text_limit: 4096 },
      config: { hash: "abc123", error: null },
      http: { enabled: true, bind: "127.0.0.1", port: Number(new URL(daemon.url).port) },
      socket: { path: null, reachable: null, env_required: true },
      rpc: { url: daemon.url, reachable: true, token_configured: true },
      faults: { desktop: false, telegram: false },
    });
    expect(typeof status.started_at).toBe("string");
    expect(status.started_at as string).toMatch(/^\d{4}-\d{2}-\d{2}T/);
  });

  it("doctor returns the checks as an array (the panel's shape)", async () => {
    const res = single((await panelCall("doctor")).body);
    expect(res.result).toEqual([
      { name: "config", ok: true, detail: "hash=abc123" },
      { name: "database", ok: true, detail: "ok" },
    ]);
    expect(daemon.calls[0]).toMatchObject({ method: "doctor", params: {} });
  });

  it("config.reload returns the hash in the panel's shape", async () => {
    const res = single((await panelCall("config.reload")).body);
    expect(res.result).toEqual({ reloaded: true, config_hash: "newhash", hash: "newhash" });
  });

  it("a method Python does not have is refused with -32601 and never reaches the daemon", async () => {
    const res = single((await panelCall("outbox.list", { status: "all", limit: 60 })).body);
    expect(res.error?.code).toBe(RPC_CODES.METHOD_NOT_FOUND);
    expect(res.error?.message).toContain("outbox.list");
    expect(res.error?.message).toContain("не поддерживается");
    expect(daemon.calls).toHaveLength(0);
  });

  it("keeps the daemon's JSON-RPC error code and message", async () => {
    daemon.override = () => ({ body: { jsonrpc: "2.0", id: 1, error: { code: -32001, message: "напоминание не найдено" } } });
    const res = single((await panelCall("reminders.done", { id: 999 })).body);
    expect(res.error).toEqual({ code: -32001, message: "напоминание не найдено" });
  });

  it("answers a batch as a batch", async () => {
    const raw = JSON.stringify([
      { jsonrpc: "2.0", id: 1, method: "system.status", params: {} },
      { jsonrpc: "2.0", id: 2, method: "reminders.list", params: { status: "all", limit: 60 } },
    ]);
    const res = await dispatchRpc(raw, PANEL, WEB_TOKEN);
    const list = res.body as JsonRpcResponse[];
    expect(Array.isArray(list)).toBe(true);
    expect(list.map((r) => r.id)).toEqual([1, 2]);
    expect((list[0].result as { mode: string }).mode).toBe("daemon");
    expect(list[1].result as unknown[]).toHaveLength(2);
  });

  it("system.selftest stays local in daemon mode and still passes 22/22", async () => {
    const res = single((await panelCall("system.selftest")).body);
    expect(res.error).toBeUndefined();
    expect(res.result).toMatchObject({ total: 22, passed: 22, failed: 0 });
    expect(daemon.calls).toHaveLength(0);
  });

  it("daemonStatus falls back with the reason when the daemon is down", async () => {
    const engine = await getEngine();
    const endpoint = engine.daemonEndpoint();
    expect(endpoint).not.toBeNull();
    await daemon.stop();
    const status = await daemonStatus(endpoint!);
    expect(status.mode).toBe("daemon");
    expect(status.rpc.reachable).toBe(false);
    expect(status.storage.note).toContain("Python-демон недоступен");
  });
});

describe("HTTP JSON-RPC client", () => {
  let daemon: FakeDaemon;

  beforeEach(async () => {
    daemon = new FakeDaemon(TOKEN);
    await daemon.start();
  });

  afterEach(async () => {
    await daemon.stop();
  });

  async function call(): Promise<unknown> {
    return httpRpcCall(daemon.url, TOKEN, { jsonrpc: "2.0", id: 1, method: "system.status", params: {} });
  }

  async function failure(): Promise<{ code: number; message: string }> {
    try {
      await call();
    } catch (err) {
      const e = err as { code: number; message: string };
      return { code: e.code, message: e.message };
    }
    throw new Error("ожидалась ошибка");
  }

  it("normalizes ASSISTANTD_RPC_URL to the /rpc endpoint and rejects anything else", () => {
    expect(rpcEndpointUrl("http://127.0.0.1:8787")).toBe("http://127.0.0.1:8787/rpc");
    expect(rpcEndpointUrl("http://127.0.0.1:8787/")).toBe("http://127.0.0.1:8787/rpc");
    expect(rpcEndpointUrl("http://127.0.0.1:8787/rpc")).toBe("http://127.0.0.1:8787/rpc");
    expect(rpcEndpointUrl("https://host.ts.net/rpc")).toBe("https://host.ts.net/rpc");
    expect(rpcEndpointUrl("http://127.0.0.1:8787/other")).toBeNull();
    expect(rpcEndpointUrl("ftp://127.0.0.1:8787")).toBeNull();
    expect(rpcEndpointUrl("http://user:pass@127.0.0.1:8787")).toBeNull();
    expect(rpcEndpointUrl("not a url")).toBeNull();
  });

  it("maps HTTP statuses to the stand's error codes without quoting the body or the token", async () => {
    const cases: Array<[number, Record<string, string>, number, string]> = [
      [401, {}, RPC_CODES.POLICY_DENIED, "ASSISTANTD_RPC_TOKEN"],
      [403, {}, RPC_CODES.POLICY_DENIED, "allowed_cidrs"],
      [429, { "retry-after": "30" }, RPC_CODES.UNAVAILABLE, "через 30 с"],
      [413, {}, RPC_CODES.INVALID_REQUEST, "1 МиБ"],
      [500, {}, RPC_CODES.UNAVAILABLE, "HTTP 500"],
    ];
    for (const [status, headers, code, needle] of cases) {
      daemon.force = { status, headers, body: { error: `secret-${status}` } };
      const err = await failure();
      expect(err.code).toBe(code);
      expect(err.message).toContain(needle);
      expect(err.message).not.toContain(`secret-${status}`);
      expect(err.message).not.toContain(TOKEN);
    }
  });

  it("a non-JSON answer or a non-object answer is an internal error, not a crash", async () => {
    daemon.force = { status: 200, rawBody: "<html>oops</html>" };
    const bad = await failure();
    expect(bad.code).toBe(RPC_CODES.INTERNAL_ERROR);
    expect(bad.message).toContain("некорректный ответ демона");
    daemon.force = { status: 200, body: ["not", "an", "object"] };
    const arr = await failure();
    expect(arr.code).toBe(RPC_CODES.INTERNAL_ERROR);
  });

  it("a daemon that does not answer in time is unavailable", async () => {
    daemon.hang = true;
    try {
      await httpRpcCall(
        daemon.url,
        TOKEN,
        { jsonrpc: "2.0", id: 1, method: "system.status", params: {} },
        50,
      );
      throw new Error("ожидалась ошибка");
    } catch (err) {
      const e = err as { code: number; message: string };
      expect(e.code).toBe(RPC_CODES.UNAVAILABLE);
      expect(e.message).toContain("не ответил за 50 мс");
    }
  });

  it("an unreachable daemon or a bad URL is unavailable with a clear message", async () => {
    await daemon.stop();
    const dead = await call().catch((err: { code: number; message: string }) => err);
    expect(dead).toMatchObject({ code: RPC_CODES.UNAVAILABLE });
    expect((dead as { message: string }).message).toContain("HTTP API демона недоступен");

    const invalid = await httpRpcCall("not a url", TOKEN, { jsonrpc: "2.0", id: 1, method: "system.status" }).catch(
      (err: { code: number; message: string }) => err,
    );
    expect(invalid).toMatchObject({ code: RPC_CODES.UNAVAILABLE });
    expect((invalid as { message: string }).message).toContain("ASSISTANTD_RPC_URL");
  });
});

describe("legacy Unix-socket fallback", () => {
  let dir: string;
  let socketPath: string;
  let server: net.Server;
  const calls: Array<{ method: string; params: Params }> = [];

  beforeEach(async () => {
    await resetEngineForTests();
    dir = mkdtempSync(join(tmpdir(), "assistantd-web-"));
    socketPath = join(dir, "control.sock");
    calls.length = 0;
    server = net.createServer((sock) => {
      let buffer = "";
      sock.on("data", (chunk) => {
        buffer += chunk.toString("utf8");
        let index = buffer.indexOf("\n");
        while (index !== -1) {
          const line = buffer.slice(0, index);
          buffer = buffer.slice(index + 1);
          const req = JSON.parse(line) as { id: unknown; method: string; params?: Params };
          const params = req.params ?? {};
          calls.push({ method: req.method, params });
          const result = req.method === "reminders.list" ? PYTHON_REMINDERS : { status: req.method };
          sock.write(`${JSON.stringify({ jsonrpc: "2.0", id: req.id, result })}\n`);
          index = buffer.indexOf("\n");
        }
      });
    });
    await new Promise<void>((resolve) => server.listen(socketPath, resolve));
    vi.stubEnv("ASSISTANTD_RPC_URL", "");
    vi.stubEnv("ASSISTANTD_SOCKET", socketPath);
    vi.stubEnv("ASSISTANTD_WEB_TOKEN", WEB_TOKEN);
  });

  afterEach(async () => {
    await resetEngineForTests();
    await new Promise<void>((resolve) => server.close(() => resolve()));
    rmSync(dir, { recursive: true, force: true });
  });

  it("speaks the same adapted protocol over ASSISTANTD_SOCKET when ASSISTANTD_RPC_URL is not set", async () => {
    const engine = await getEngine();
    expect(engine.mode).toBe("daemon");
    expect(engine.daemonEndpoint()?.transport).toBe("socket");
    const res = single((await panelCall("reminders.list", { status: "all", limit: 60 })).body);
    expect(calls[0]).toEqual({ method: "reminders.list", params: {} });
    const rows = res.result as Array<Record<string, unknown>>;
    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatchObject({ dueAt: "2026-12-24T10:00:00.000Z", snoozeCount: 0, createdBy: "user" });
  });
});
