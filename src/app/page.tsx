import { headers } from "next/headers";
import { getEngine } from "@/core/engine";
import { Panel } from "@/components/Panel";
import { EXPECTED_TABLES } from "@/core/types";
import { daemonStatus } from "@/core/daemon";
import { isDbConfigured } from "@/db";
import { isPanelPeerAllowed, PEER_IP_HEADER } from "@/lib/peer";
import type { Bootstrap, StatusSnapshot } from "@/lib/panel";

export const dynamic = "force-dynamic";

function fallbackStatus(note: string): StatusSnapshot {
  return {
    version: "0.1.0",
    mode: "embedded",
    worker: "—",
    lease_held: false,
    started_at: new Date().toISOString(),
    uptime_seconds: 0,
    storage: {
      kind: isDbConfigured() ? "postgres" : "memory",
      note,
      schema_version: 0,
      tables: 0,
      expected_tables: EXPECTED_TABLES.length,
    },
    scheduler: { ticks: 0, last_tick_at: null, tick_age_seconds: null, last_housekeeping_at: null },
    counts: {
      reminders: { pending: 0, notified: 0, done: 0, cancelled: 0, total: 0 },
      outbox: { pending: 0, sent: 0, dead: 0, total: 0 },
    },
    channels: { desktop: true, telegram: false, enabled: ["desktop"], text_limit: 4096, effective_text_limit: 4096 },
    config: { hash: "—", error: note },
    http: {
      enabled: false,
      bind: "127.0.0.1",
      port: 8787,
      allowed_cidrs: ["127.0.0.1/32", "::1/128"],
      max_failed_auth: 10,
      auth_window_seconds: 300,
    },
    socket: { path: null, reachable: null, env_required: false },
    rpc: { url: null, reachable: null, token_configured: false },
    faults: { desktop: false, telegram: false },
  };
}

export default async function Page() {
  const requestHeaders = await headers();
  if (!isPanelPeerAllowed(requestHeaders.get(PEER_IP_HEADER))) {
    return (
      <main style={{ padding: 24 }}>
        <h1>assistantd</h1>
        <p>Панель доступна только локально (loopback). Для удалённого доступа используйте HTTP API /api/rpc.</p>
      </main>
    );
  }
  let bootstrap: Bootstrap = {
    status: fallbackStatus("ядро ещё не инициализировано"),
    reminders: [],
    outbox: [],
    audit: [],
  };

  try {
    const engine = await getEngine();
    if (engine.mode === "daemon") {
      // В режиме демона состояние — у Python-демона; список напоминаний клиент
      // получает через /api/control уже с ASSISTANTD_WEB_TOKEN (как и раньше).
      const endpoint = engine.daemonEndpoint();
      bootstrap = {
        ...bootstrap,
        status: endpoint ? await daemonStatus(endpoint) : fallbackStatus("режим демона без транспорта"),
      };
    } else {
      const ctx = { transport: "internal", actor: "panel", actorId: "ssr", remote: false } as const;
      const [status, reminders, outbox, audit] = await Promise.all([
        engine.status(),
        engine.reminders.list({ status: "all", limit: 60 }),
        engine.store.listOutbox({ status: "all", limit: 60 }),
        engine.audit.list({ limit: 80 }),
      ]);
      void ctx;
      bootstrap = {
        status: status as unknown as StatusSnapshot,
        reminders,
        outbox,
        audit,
      };
    }
  } catch (err) {
    bootstrap = {
      ...bootstrap,
      status: fallbackStatus(err instanceof Error ? err.message : String(err)),
    };
  }

  return <Panel bootstrap={bootstrap} />;
}
