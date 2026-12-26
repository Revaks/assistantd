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
import { PanelRpcError } from "@/lib/panel";
import { GET as healthGET } from "@/app/api/health/route";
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
  /** Любые HTTP-запросы, включая OPTIONS и редиректы (для проверки, что редирект не выполнен). */
  hits = 0;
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
    this.hits += 1;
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
      case "outbox.list":
        return {
          result: [
            {
              id: 7,
              channel: "telegram",
              payload: { text: "привет" },
              dedup_key: null,
              status: "pending",
              attempts: 1,
              next_attempt_at: "2026-12-24T12:00:00.000Z",
              last_error: null,
              created_at: "2026-12-24T11:00:00.000Z",
              sent_at: null,
            },
          ],
        };
      case "outbox.retry":
        return {
          result: {
            id: params.id,
            channel: "telegram",
            payload: { text: "привет" },
            dedup_key: null,
            status: "pending",
            attempts: 0,
            next_attempt_at: "2026-12-24T12:00:00.000Z",
            last_error: null,
            created_at: "2026-12-24T11:00:00.000Z",
            sent_at: null,
          },
        };
      case "audit.list":
      case "audit.tail":
        return {
          result: [
            {
              id: 5,
              ts: "2026-12-24T11:00:00.000Z",
              actor: "user",
              actor_id: "user",
              action: "reminders.create",
              target: "1",
              args: {},
              result: "ok",
              detail: null,
              run_id: null,
            },
          ],
        };
      case "config.get":
        return { result: { policy: { desktop: { enabled: true } }, hash: "abc", config_hash: "abc", error: null, defaults: {} } };
      case "config.apply":
        return { result: { ok: true, reloaded: true, hash: "newhash", config_hash: "newhash", policy: params.policy } };
      case "system.api_token":
        return { result: { token: "tok", source: "secrets/api_token", note: "память вкладки" } };
      case "system.methods":
        return { result: ["system.status", "outbox.list"] };
      case "system.fault":
        return { result: { channel: params.channel, enabled: params.enabled, faults: { desktop: false, telegram: true } } };
      case "system.simulate":
        return { result: { created: [1, 2], fired: 2, misfired: 2 } };
      case "housekeeping.run":
        return { result: { events: 0, runs: 0, audit: 0 } };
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
    vi.stubEnv("ASSISTANTD_SOCKET", "/nonexistent/assistantd/control.sock");
    const engine = await getEngine();
    expect(engine.mode).toBe("daemon");
    expect(engine.storageKind).toBe("memory");
    expect(engine.socketPath).toBeNull(); // сокет не используется, когда задан ASSISTANTD_RPC_URL
    const endpoint = engine.daemonEndpoint();
    expect(endpoint?.transport).toBe("http");
    expect(endpoint?.url).toBe(`${daemon.url}/rpc`);
    expect(endpoint?.reachable).toBe(true); // OPTIONS-проба: сервер ответил 405, аутентификация не тратилась
    expect(daemon.calls).toHaveLength(0);
    const status = await engine.status();
    expect((status.rpc as { url: string }).url).toBe(`${daemon.url}/rpc`);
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

    single((await panelCall("reminders.add", { text: "кофе", at: "2999-01-01T00:00:00Z" })).body);
    expect(daemon.calls[1]).toMatchObject({ method: "reminders.add", params: { text: "кофе", at: "2999-01-01T00:00:00Z" } });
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
      daemon_transport: "http",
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
      rpc: { url: `${daemon.url}/rpc`, reachable: true, token_configured: true, error: null },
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
    const res = single((await panelCall("events.list", { limit: 60 })).body);
    expect(res.error?.code).toBe(RPC_CODES.METHOD_NOT_FOUND);
    expect(res.error?.message).toContain("events.list");
    expect(res.error?.message).toContain("не поддерживается");
    expect(daemon.calls).toHaveLength(0);
  });

  it("outbox.list and audit.list reach the daemon and adapt to the panel shapes", async () => {
    const outbox = single((await panelCall("outbox.list", { status: "all", limit: 60 })).body);
    expect(outbox.result).toEqual([
      expect.objectContaining({
        id: 7,
        channel: "telegram",
        payload: { text: "привет", severity: "info" },
        dedupKey: null,
        status: "pending",
        attempts: 1,
        nextAttemptAt: "2026-12-24T12:00:00.000Z",
        lastError: null,
        sentAt: null,
      }),
    ]);
    const audit = single((await panelCall("audit.list", { limit: 80 })).body);
    expect(audit.result).toEqual([
      expect.objectContaining({ id: 5, actor: "user", actorId: "user", action: "reminders.create", reminderId: 1 }),
    ]);
    expect(daemon.calls.map((c) => c.method)).toEqual(["outbox.list", "audit.list"]);
  });

  it("config.apply, system.api_token and system.methods are daemon methods now", async () => {
    const applied = single((await panelCall("config.apply", { policy: { desktop: { enabled: false } } })).body);
    expect(applied.result).toEqual(
      expect.objectContaining({ hash: "newhash", reloaded: true, policy: { desktop: { enabled: false } } }),
    );
    const token = single((await panelCall("system.api_token")).body);
    expect(token.result).toEqual(expect.objectContaining({ token: "tok" }));
    const methods = single((await panelCall("system.methods")).body);
    expect(methods.result).toContain("outbox.list");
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

  it("panelStatus is fail-closed: without a valid web token the daemon is not asked", async () => {
    const engine = await getEngine();
    const locked = await engine.panelStatus(null);
    expect(locked.mode).toBe("daemon");
    expect(locked.worker).toBe("locked");
    expect(locked.counts.reminders.total).toBe(0);
    expect(locked.config.hash).toBe("");
    expect(locked.storage.note).toContain("ASSISTANTD_WEB_TOKEN");
    expect(locked.rpc.url).toBe(`${daemon.url}/rpc`);
    expect(daemon.calls).toHaveLength(0);

    const wrong = await engine.panelStatus("short");
    expect(wrong.worker).toBe("locked");
    expect(daemon.calls).toHaveLength(0);

    const okStatus = await engine.panelStatus(WEB_TOKEN);
    expect(okStatus.worker).toBe("python-daemon");
    expect(okStatus.counts.reminders.pending).toBe(2);
    expect(daemon.calls).toHaveLength(1);
  });

  it("panelStatus stays locked when ASSISTANTD_WEB_TOKEN is missing or too short", async () => {
    await resetEngineForTests();
    vi.stubEnv("ASSISTANTD_WEB_TOKEN", "too-short");
    const engine = await getEngine();
    expect(engine.verifyWebToken("too-short")).toBe(false);
    const status = await engine.panelStatus("too-short");
    expect(status.worker).toBe("locked");
    expect(daemon.calls).toHaveLength(0);
    // POST без валидного секрета на сервере — 401, даже если клиент прислал тот же короткий токен
    const res = await panelCall("system.status", {}, { webToken: "too-short" });
    expect(res.status).toBe(401);
    expect(single(res.body).error?.code).toBe(RPC_CODES.POLICY_DENIED);
    expect(daemon.calls).toHaveLength(0);

    vi.stubEnv("ASSISTANTD_WEB_TOKEN", "");
    const unset = await engine.panelStatus(WEB_TOKEN);
    expect(unset.worker).toBe("locked");
    expect((await panelCall("system.status", {}, { webToken: WEB_TOKEN })).status).toBe(401);
    expect(daemon.calls).toHaveLength(0);
  });

  it("a bad ASSISTANTD_RPC_URL with credentials or query never reaches status or health", async () => {
    for (const bad of ["http://user:supersecret@127.0.0.1:8787", "http://127.0.0.1:8787?token=supersecret"]) {
      await resetEngineForTests();
      vi.stubEnv("ASSISTANTD_RPC_URL", bad);
      const engine = await getEngine();
      expect(engine.mode).toBe("daemon");
      expect(engine.daemonEndpoint()?.url).toBeNull();
      expect(engine.daemonEndpoint()?.transport).toBe("http");
      const status = await engine.status();
      expect(status.daemon_transport).toBe("http");
      expect(status.rpc).toMatchObject({ url: null, token_configured: true, error: expect.stringContaining("ASSISTANTD_RPC_URL") });
      const doctor = await engine.doctor();
      const check = doctor.find((c) => c.name === "http_jsonrpc");
      expect(check?.ok).toBe(false);
      expect(JSON.stringify(status)).not.toContain("supersecret");
      expect(JSON.stringify(doctor)).not.toContain("supersecret");
      const healthText = await (await healthGET()).text();
      expect(healthText).not.toContain("supersecret");

      const res = single((await panelCall("reminders.list", { status: "all" })).body);
      expect(res.error?.code).toBe(RPC_CODES.UNAVAILABLE);
      expect(res.error?.message).toContain("ASSISTANTD_RPC_URL");
      expect(res.error?.message).not.toContain("supersecret");
      expect(daemon.calls).toHaveLength(0);
    }
  });

  it("a token with control characters is refused without echoing it", async () => {
    await resetEngineForTests();
    vi.stubEnv("ASSISTANTD_RPC_TOKEN", "abc\r\nX-Bad: 1");
    const engine = await getEngine();
    const status = await engine.status();
    expect(status.rpc).toMatchObject({ token_configured: false, error: expect.stringContaining("ASSISTANTD_RPC_TOKEN") });
    expect(JSON.stringify(status)).not.toContain("X-Bad");
    const res = single((await panelCall("reminders.list", { status: "all" })).body);
    expect(res.error?.code).toBe(RPC_CODES.UNAVAILABLE);
    expect(res.error?.message).not.toContain("X-Bad");
  });

  it("a past at is refused like in the embedded core", async () => {
    const res = single((await panelCall("reminders.add", { text: "вчера", at: "2020-01-01T00:00:00Z" })).body);
    expect(res.error?.code).toBe(RPC_CODES.INVALID_PARAMS);
    expect(res.error?.message).toContain("не в прошлом");
    expect(daemon.calls).toHaveLength(0);
  });

  it("strict parameter types are normalized or refused before the daemon is asked", async () => {
    const done = single((await panelCall("reminders.done", { id: "1" })).body);
    expect(done.error).toBeUndefined();
    expect(daemon.calls[0]).toMatchObject({ method: "reminders.done", params: { id: 1 } });

    const snoozed = single((await panelCall("reminders.snooze", { id: "2", after: 7 })).body);
    expect(snoozed.error).toBeUndefined();
    expect(daemon.calls[1]).toMatchObject({ method: "reminders.snooze", params: { id: 2, minutes: 7 } });

    const stringMinutes = single((await panelCall("reminders.snooze", { id: 2, minutes: "15" })).body);
    expect(stringMinutes.error).toBeUndefined();
    expect(daemon.calls[2]).toMatchObject({ method: "reminders.snooze", params: { id: 2, minutes: 15 } });

    const before = daemon.calls.length;
    for (const [method, params] of [
      ["reminders.done", { id: 1.5 }],
      ["reminders.done", {}],
      ["reminders.done", { id: -1 }],
      ["reminders.snooze", { id: 2, minutes: 1.5 }],
      ["reminders.list", { status: "bogus" }],
    ] as Array<[string, Params]>) {
      const res = single((await panelCall(method, params)).body);
      expect(res.error?.code).toBe(RPC_CODES.INVALID_PARAMS);
    }
    expect(daemon.calls.length).toBe(before);
  });

  it("maps Python app error codes to panel labels", async () => {
    daemon.override = () => ({
      body: { jsonrpc: "2.0", id: 1, error: { code: -32002, message: "напоминание уже выполнено" } },
    });
    const invalidState = single((await panelCall("reminders.done", { id: 1 })).body);
    expect(invalidState.error).toEqual({ code: -32002, message: "напоминание уже выполнено", data: { label: "INVALID_STATE" } });

    daemon.override = () => ({
      body: { jsonrpc: "2.0", id: 1, error: { code: -32003, message: "policy.yaml: bad" } },
    });
    const configError = single((await panelCall("config.reload")).body);
    expect(configError.error).toEqual({ code: -32003, message: "policy.yaml: bad", data: { label: "CONFIG_ERROR" } });

    // HTTP-статус 401 от нашего клиента — это POLICY_DENIED, а не INVALID_STATE
    daemon.override = null;
    daemon.force = { status: 401, body: { error: "unauthorized" } };
    const unauthorized = single((await panelCall("reminders.done", { id: 1 })).body);
    expect(unauthorized.error?.code).toBe(RPC_CODES.POLICY_DENIED);
    expect(unauthorized.error?.data).toBeUndefined();
    expect(unauthorized.error?.message).toContain("ASSISTANTD_RPC_TOKEN");

    expect(new PanelRpcError(-32002, "x", "INVALID_STATE").label).toBe("INVALID_STATE");
    expect(new PanelRpcError(-32002, "x").label).toBe("POLICY_DENIED");
  });

  it("all stand methods Python does not have are refused without asking the daemon", async () => {
    for (const method of ["system.shutdown", "system.probe", "events.list"]) {
      const res = single((await panelCall(method, {})).body);
      expect(res.error?.code).toBe(RPC_CODES.METHOD_NOT_FOUND);
      expect(res.error?.message).toContain(method);
    }
    expect(daemon.calls).toHaveLength(0);
  });

  it("validates the JSON-RPC request form in daemon mode and answers notifications with null", async () => {
    const wrongVersion = single(
      (await panelCall("x", {}, { raw: JSON.stringify({ jsonrpc: "1.0", id: 1, method: "reminders.list" }) })).body,
    );
    expect(wrongVersion.error?.code).toBe(RPC_CODES.INVALID_REQUEST);
    expect(wrongVersion.error?.message).toContain("jsonrpc");

    const arrayParams = single(
      (await panelCall("reminders.list", {}, { raw: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "reminders.list", params: ["x"] }) })).body,
    );
    expect(arrayParams.error?.code).toBe(RPC_CODES.INVALID_PARAMS);
    expect(arrayParams.error?.message).toContain("params");

    const emptyBatch = single((await panelCall("x", {}, { raw: "[]" })).body);
    expect(emptyBatch.error?.code).toBe(RPC_CODES.INVALID_REQUEST);
    expect(emptyBatch.error?.message).toContain("пакетный вызов");
    expect(daemon.calls).toHaveLength(0);

    // порядок важен: без web-токена даже плохой batch получает 401, а не -32600
    const unauthBatch = await panelCall("x", {}, { webToken: null, raw: "[]" });
    expect(unauthBatch.status).toBe(401);
    expect(single(unauthBatch.body).error?.code).toBe(RPC_CODES.POLICY_DENIED);
    expect(daemon.calls).toHaveLength(0);

    const notification = await dispatchRpc(
      JSON.stringify({ jsonrpc: "2.0", method: "reminders.list", params: {} }),
      PANEL,
      WEB_TOKEN,
    );
    expect(notification.body).toBeNull();
    expect(daemon.calls).toHaveLength(1);
    expect(daemon.calls[0].method).toBe("reminders.list");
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
    expect(rpcEndpointUrl("http://127.0.0.1:8787?token=secret")).toBeNull();
    expect(rpcEndpointUrl("http://127.0.0.1:8787/rpc#secret")).toBeNull();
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

  it("does not follow redirects, so the token never leaves for another address", async () => {
    const target = new FakeDaemon(TOKEN);
    await target.start();
    try {
      daemon.force = { status: 302, headers: { location: `${target.url}/rpc` }, body: {} };
      const err = await failure();
      expect(err.code).toBe(RPC_CODES.UNAVAILABLE);
      expect(target.hits).toBe(0);
    } finally {
      await target.stop();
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
          if (req.method === "reminders.done") {
            sock.write(`${JSON.stringify({ jsonrpc: "2.0", id: req.id, error: { code: -32002, message: "уже выполнено" } })}\n`);
          } else {
            const result =
              req.method === "reminders.list"
                ? PYTHON_REMINDERS
                : req.method === "doctor"
                  ? { checks: [{ name: "config", ok: true, detail: "hash=abc123" }] }
                  : req.method === "system.status"
                    ? PYTHON_STATUS
                    : { status: req.method };
            sock.write(`${JSON.stringify({ jsonrpc: "2.0", id: req.id, result })}\n`);
          }
          index = buffer.indexOf("\n");
        }
      });
    });
    await new Promise<void>((resolve) => server.listen(socketPath, resolve));
    vi.stubEnv("ASSISTANTD_RPC_URL", "");
    vi.stubEnv("ASSISTANTD_SOCKET", socketPath);
    vi.stubEnv("ASSISTANTD_WEB_TOKEN", WEB_TOKEN);
    // ASSISTANTD_RPC_TOKEN в socket-режиме не используется: даже невалидные символы не должны ломать статус
    vi.stubEnv("ASSISTANTD_RPC_TOKEN", "abc\r\nX-Bad: 1");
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

  it("keeps the same fail-closed status and item adaptation over the legacy socket", async () => {
    const engine = await getEngine();
    const locked = await engine.panelStatus(null);
    expect(locked.worker).toBe("locked");
    expect(locked.rpc).toMatchObject({ url: null, reachable: null, token_configured: false });
    expect(locked.socket.path).toBe(socketPath);
    expect(calls).toHaveLength(0);

    const status = await engine.panelStatus(WEB_TOKEN);
    expect(status.mode).toBe("daemon");
    expect(status.worker).toBe("python-daemon");
    expect(status.socket).toMatchObject({ path: socketPath, reachable: true });
    expect(status.rpc).toMatchObject({ url: null, reachable: null, token_configured: false, error: null });
    expect(status.daemon_transport).toBe("socket");
    expect(calls).toHaveLength(1);

    // невалидный ASSISTANTD_RPC_TOKEN не относится к socket-транспорту и не всплывает в local doctor
    const localDoctor = await engine.doctor();
    const socketCheck = localDoctor.find((c) => c.name === "unix_socket");
    expect(socketCheck?.ok).toBe(true);
    expect(socketCheck?.detail).not.toContain("ASSISTANTD_RPC_TOKEN");

    const doctor = single((await panelCall("doctor")).body);
    expect(doctor.result).toEqual([{ name: "config", ok: true, detail: "hash=abc123" }]);

    // ошибки Python через сокет получают ту же подпись, что и через HTTP
    const invalidState = single((await panelCall("reminders.done", { id: 1 })).body);
    expect(invalidState.error).toEqual({ code: -32002, message: "уже выполнено", data: { label: "INVALID_STATE" } });
  });
});
