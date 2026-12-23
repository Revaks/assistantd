import { beforeEach, describe, expect, it, vi } from "vitest";

const WEB_TOKEN = "web-token-for-tests-0123456789abcdef0123456789abcdef";

type StubEngine = {
  mode: "embedded" | "daemon";
  panelStatus: ReturnType<typeof vi.fn>;
  status: ReturnType<typeof vi.fn>;
  reminders?: { list: ReturnType<typeof vi.fn> };
  store?: { listOutbox: ReturnType<typeof vi.fn> };
  audit?: { list: ReturnType<typeof vi.fn> };
};

const state = vi.hoisted(() => ({ engine: null as StubEngine | null }));

vi.mock("next/headers", () => ({
  cookies: async () => ({
    get: () => undefined,
    set: () => undefined,
  }),
  headers: async () => new Headers({ "x-assistantd-peer-ip": "127.0.0.1" }),
}));
vi.mock("@/core/engine", () => ({ getEngine: async () => state.engine }));
vi.mock("@/components/Panel", () => ({ Panel: () => null }));

import { GET } from "@/app/api/control/route";
import Page from "@/app/page";
import type { Bootstrap } from "@/lib/panel";

function daemonEngine(token: string): StubEngine {
  return {
    mode: "daemon",
    panelStatus: vi.fn(async (candidate: string | null) => ({
      mode: "daemon",
      worker: candidate === token ? "python-daemon" : "locked",
      version: "0.1.0",
      counts: { reminders: { pending: 0, notified: 0, done: 0, cancelled: 0, total: 0 }, outbox: { pending: 0, sent: 0, dead: 0, total: 0 } },
      config: { hash: candidate === token ? "abc123" : "", error: null },
    })),
    status: vi.fn(async () => ({ mode: "embedded", worker: "web-test" })),
  };
}

describe("GET /api/control and SSR in daemon mode", () => {
  beforeEach(() => {
    state.engine = daemonEngine(WEB_TOKEN);
  });

  it("passes the x-assistantd-token header to panelStatus and returns the unlocked status", async () => {
    const request = new Request("http://127.0.0.1:3000/api/control", {
      headers: { "x-assistantd-peer-ip": "127.0.0.1", "x-assistantd-token": WEB_TOKEN },
    });
    const response = await GET(request);
    expect(response.status).toBe(200);
    const body = (await response.json()) as Record<string, unknown>;
    expect(body.worker).toBe("python-daemon");
    expect(body.config).toMatchObject({ hash: "abc123" });
    expect(typeof body.session_id).toBe("string");
    expect(state.engine?.panelStatus).toHaveBeenCalledWith(WEB_TOKEN);
  });

  it("passes null without the header, so the daemon is not asked and the status is locked", async () => {
    const request = new Request("http://127.0.0.1:3000/api/control", {
      headers: { "x-assistantd-peer-ip": "127.0.0.1" },
    });
    const response = await GET(request);
    const body = (await response.json()) as Record<string, unknown>;
    expect(body.worker).toBe("locked");
    expect(body.config).toMatchObject({ hash: "" });
    expect(state.engine?.panelStatus).toHaveBeenCalledWith(null);
  });

  it("keeps the embedded mode on engine.status() and never calls panelStatus", async () => {
    state.engine = {
      mode: "embedded",
      panelStatus: vi.fn(async () => { throw new Error("не должен вызываться"); }),
      status: vi.fn(async () => ({ mode: "embedded", worker: "web-test" })),
    };
    const request = new Request("http://127.0.0.1:3000/api/control", {
      headers: { "x-assistantd-peer-ip": "127.0.0.1" },
    });
    const response = await GET(request);
    const body = (await response.json()) as Record<string, unknown>;
    expect(body.worker).toBe("web-test");
    expect(state.engine.panelStatus).not.toHaveBeenCalled();
    expect(state.engine.status).toHaveBeenCalledTimes(1);
  });

  it("refuses a non-loopback peer before any engine work", async () => {
    const request = new Request("http://127.0.0.1:3000/api/control", {
      headers: { "x-assistantd-peer-ip": "10.9.8.7", "x-assistantd-token": WEB_TOKEN },
    });
    const response = await GET(request);
    expect(response.status).toBe(403);
    expect(state.engine?.panelStatus).not.toHaveBeenCalled();
  });

  it("SSR passes null: without a web token the bootstrap is locked and carries no lists", async () => {
    const element = (await Page()) as unknown as { props: { bootstrap: Bootstrap } };
    const bootstrap = element.props.bootstrap;
    expect(bootstrap.status.mode).toBe("daemon");
    expect(bootstrap.status.worker).toBe("locked");
    expect(bootstrap.reminders).toEqual([]);
    expect(bootstrap.outbox).toEqual([]);
    expect(bootstrap.audit).toEqual([]);
    expect(state.engine?.panelStatus).toHaveBeenCalledWith(null);
  });
});
