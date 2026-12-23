import { createHash, randomBytes, timingSafeEqual } from "node:crypto";
import { RpcDispatcher, RPC_CODES, RpcError, redactArgs, type RpcContext } from "@/lib/rpc";
import { isLoopbackIp } from "@/lib/peer";
import { formatUtc, utcNow } from "@/lib/timeutil";
import { isDbConfigured } from "@/db";
import { EventBus } from "./bus";
import {
  DEFAULT_POLICY,
  ConfigError,
  validatePolicy,
  type PolicyConfig,
} from "./policy";
import { MemoryStore } from "./memoryStore";
import { PgStore } from "./pgStore";
import {
  AuditLogger,
  Housekeeping,
  OutboxSender,
  ReminderService,
  SystemClock,
  type Clock,
} from "./services";
import { DesktopChannel, TelegramChannel, type OutboxTransport } from "./transports";
import { renewLeaseInStore } from "./lease";
import { EXPECTED_TABLES, TEXT_LIMIT, type ChannelName } from "./types";
import { socketAvailable, socketCall } from "./socket";
import { daemonLockedStatus, daemonStatus, httpRpcAvailable, rpcEndpointUrl, type DaemonEndpoint } from "./daemon";
import type { StatusSnapshot } from "@/lib/panel";

export const VERSION = "0.1.0";

export type EngineMode = "embedded" | "daemon";

export interface FaultInjection {
  desktop: boolean;
  telegram: boolean;
}

interface EngineGlobal {
  __assistantdEngine?: Engine;
  __assistantdEnginePromise?: Promise<Engine>;
}

const g = globalThis as typeof globalThis & EngineGlobal;

export class Engine {
  readonly bus = new EventBus();
  readonly dispatcher = new RpcDispatcher();
  readonly workerId = `web-${randomBytes(4).toString("hex")}`;
  readonly startedAt = utcNow();

  store!: MemoryStore | PgStore;
  clock: Clock = new SystemClock();
  audit!: AuditLogger;
  reminders!: ReminderService;
  outbox!: OutboxSender;
  housekeeping!: Housekeeping;

  policy: PolicyConfig = DEFAULT_POLICY;
  policyHash = "";
  configError: string | null = null;

  storageKind: "postgres" | "memory" = "memory";
  storageNote: string | null = null;
  apiToken = "";

  fault: FaultInjection = { desktop: false, telegram: false };

  ticks = 0;
  lastTickAt: string | null = null;
  lastHousekeepingAt: string | null = null;
  leaseHeld = false;
  leaseStaleByMs = 0;

  mode: EngineMode = "embedded";
  /** HTTP JSON-RPC Python-демона (ASSISTANTD_RPC_URL) — основной боевой транспорт. */
  daemonTransport: "http" | "socket" | null = null;
  /** Нормализованный URL демона (http://host:port/rpc), без credentials и query. */
  rpcUrl: string | null = null;
  rpcToken: string | null = null;
  rpcReachable: boolean | null = null;
  /** Проблема с ASSISTANTD_RPC_URL/ASSISTANTD_RPC_TOKEN (без значения env). */
  rpcConfigError: string | null = null;
  /** Legacy fallback: Unix-сокет демона (ASSISTANTD_SOCKET), если ASSISTANTD_RPC_URL не задан. */
  socketPath: string | null = null;
  socketReachable: boolean | null = null;

  private timer: NodeJS.Timeout | null = null;
  private ticking = false;
  private wakeRequested = false;
  private stopped = false;
  private transports!: Map<ChannelName, OutboxTransport>;

  static async instance(): Promise<Engine> {
    if (g.__assistantdEngine && !g.__assistantdEngine.stopped) return g.__assistantdEngine;
    if (!g.__assistantdEnginePromise) {
      const promise: Promise<Engine> = (async () => {
        const engine = new Engine();
        await engine.init();
        return engine;
      })().then(
        (engine) => {
          // если, пока шёл init(), синглтон сбросили, старый движок не должен занять его место
          if (g.__assistantdEnginePromise === promise) g.__assistantdEngine = engine;
          return engine;
        },
        (err) => {
          if (g.__assistantdEnginePromise === promise) g.__assistantdEnginePromise = undefined;
          throw err;
        },
      );
      g.__assistantdEnginePromise = promise;
    }
    return g.__assistantdEnginePromise;
  }

  /* ---------------- init ---------------- */

  private async init(): Promise<void> {
    const rawRpcUrl = process.env.ASSISTANTD_RPC_URL?.trim() || null;
    const rawRpcToken = process.env.ASSISTANTD_RPC_TOKEN?.trim() || null;
    const errors: string[] = [];
    if (rawRpcUrl) {
      this.rpcUrl = rpcEndpointUrl(rawRpcUrl); // безопасное представление; исходная строка не хранится
      if (!this.rpcUrl) {
        errors.push(
          "ASSISTANTD_RPC_URL должен быть http(s)-URL демона без credentials и query, например http://127.0.0.1:8787",
        );
      }
      if (rawRpcToken) {
        // Значение уходит в HTTP-заголовок: только печатный ASCII без пробелов и управляющих символов.
        // В socket/embedded-режиме ASSISTANTD_RPC_TOKEN не используется и не проверяется.
        if (/^[\x21-\x7e]+$/.test(rawRpcToken)) this.rpcToken = rawRpcToken;
        else errors.push("ASSISTANTD_RPC_TOKEN содержит недопустимые символы (нужен печатный ASCII без пробелов)");
      }
    }
    this.rpcConfigError = errors.length ? errors.join("; ") : null;
    // HTTP JSON-RPC приоритетнее legacy-сокета: если задан ASSISTANTD_RPC_URL, сокет не используется.
    this.socketPath = rawRpcUrl ? null : process.env.ASSISTANTD_SOCKET?.trim() || null;
    if (rawRpcUrl) {
      this.mode = "daemon";
      this.daemonTransport = "http";
      this.rpcReachable = this.rpcUrl ? await httpRpcAvailable(this.rpcUrl) : false;
      // В режиме демона напоминания/outbox живут в SQLite демона. Встроенное
      // хранилище нужно только для policy/HTTP-аудита панели; PostgreSQL не трогаем.
      this.store = new MemoryStore();
      this.storageKind = "memory";
      this.storageNote =
        "режим демона (HTTP JSON-RPC): состояние — в Python-демоне; встроенное хранилище — только policy и аудит HTTP-панели";
    } else if (this.socketPath) {
      this.mode = "daemon";
      this.daemonTransport = "socket";
      this.socketReachable = await socketAvailable(this.socketPath);
      this.store = new MemoryStore();
      this.storageKind = "memory";
      this.storageNote =
        "режим демона (legacy Unix-сокет): напоминания идут через сокет; встроенное хранилище — только политика и аудит HTTP-панели";
    } else {
      this.storageKind = isDbConfigured() ? "postgres" : "memory";
      try {
        const pg = await PgStore.connect();
        if (pg) {
          await pg.migrate();
          this.store = pg;
        } else {
          this.store = new MemoryStore();
          this.storageKind = "memory";
          this.storageNote = "DATABASE_URL не задан — состояние живёт в памяти процесса";
        }
      } catch (err) {
        this.store = new MemoryStore();
        this.storageKind = "memory";
        this.storageNote = `PostgreSQL недоступен (${(err as Error).message.slice(0, 120)}) — деградация в память`;
      }
    }
    await this.store.migrate();

    this.audit = new AuditLogger(this.store, this.bus, this.clock);
    await this.ensureApiToken();

    this.transports = new Map<ChannelName, OutboxTransport>([
      [
        "desktop",
        new DesktopChannel({
          bus: this.bus,
          enabled: () => this.policy.desktop.enabled,
          fault: () => this.fault.desktop,
        }),
      ],
      [
        "telegram",
        new TelegramChannel({
          token: () => telegramToken(),
          allowedUserIds: () => this.policy.telegram.allowed_user_ids,
          enabled: () => this.policy.telegram.enabled && Boolean(telegramToken()),
          fault: () => this.fault.telegram,
        }),
      ],
    ]);

    this.reminders = new ReminderService({
      store: this.store,
      audit: this.audit,
      bus: this.bus,
      policy: () => this.policy,
      clock: this.clock,
      enabledChannels: () => this.enabledChannels(),
      wakeOutbox: () => {
        this.wakeRequested = true;
      },
    });
    this.outbox = new OutboxSender({
      store: this.store,
      audit: this.audit,
      bus: this.bus,
      policy: () => this.policy,
      clock: this.clock,
      transports: this.transports,
    });
    this.housekeeping = new Housekeeping({
      store: this.store,
      policy: () => this.policy,
      clock: this.clock,
      bus: this.bus,
    });

    await this.startupReconciliation();
    this.registerMethods();

    this.startLoop();
  }

  telegramConfigured(): boolean {
    return Boolean(telegramToken());
  }

  enabledChannels(): ChannelName[] {
    const out: ChannelName[] = [];
    if (this.policy.desktop.enabled) out.push("desktop");
    if (this.policy.telegram.enabled && this.telegramConfigured()) out.push("telegram");
    return out;
  }

  private async ensureApiToken(): Promise<void> {
    const fromEnv = process.env.ASSISTANTD_API_TOKEN?.trim();
    if (fromEnv && fromEnv.length >= 32) {
      this.apiToken = fromEnv;
      await this.store.metaSet("api_token_source", "env");
      return;
    }
    const existing = await this.store.metaGet("api_token");
    if (existing && existing.length >= 32) {
      this.apiToken = existing;
      await this.store.metaSet("api_token_source", "store");
      return;
    }
    this.apiToken = randomBytes(32).toString("hex");
    await this.store.metaSet("api_token", this.apiToken);
    await this.store.metaSet("api_token_source", "generated");
  }

  /** Разбор и проверка policy.yaml / JSON-документа. Ошибка не меняет last-known-good. */
  async applyPolicyDoc(doc: unknown, opts: { persist: boolean; actor: string }): Promise<PolicyConfig> {
    const { policy, errors } = validatePolicy(doc);
    if (errors.length) {
      this.configError = errors.join("; ");
      await this.audit.write({
        actor: opts.actor,
        action: "config.reload",
        result: "error",
        detail: this.configError,
        args: doc,
      });
      // критический алерт с дедупликацией по хэшу ошибки (спека §5.1)
      const hash = createHash("sha256").update(this.configError).digest("hex").slice(0, 16);
      const hour = formatUtc(this.clock.now()).slice(0, 13);
      await this.enqueueAlert({
        text: `assistantd: конфиг отклонён\n${this.configError}`,
        severity: "critical",
        dedupKey: `config-error:${hash}:${hour}`,
      });
      this.bus.publish({ kind: "config.error", ts: formatUtc(this.clock.now()), payload: { errors } });
      throw new ConfigError(errors);
    }
    this.policy = policy;
    this.policyHash = createHash("sha256").update(JSON.stringify(policy)).digest("hex").slice(0, 16);
    this.configError = null;
    if (opts.persist) await this.store.metaSet("policy_json", JSON.stringify(doc));
    await this.audit.write({
      actor: opts.actor,
      action: "config.reload",
      result: "ok",
      detail: `hash=${this.policyHash}`,
      args: { hash: this.policyHash },
    });
    this.bus.publish({ kind: "config.reloaded", ts: formatUtc(this.clock.now()), payload: { hash: this.policyHash } });
    return policy;
  }

  /** Путь/время XDG, как в плане (Task 1) — для диагностики в панели. */
  paths(): Record<string, string> {
    const home = process.env.HOME ?? "/";
    const uid = typeof process.getuid === "function" ? process.getuid() : 1000;
    const configDir = `${process.env.XDG_CONFIG_HOME ?? `${home}/.config`}/assistantd`;
    const dataDir = `${process.env.XDG_DATA_HOME ?? `${home}/.local/share`}/assistantd`;
    const runtimeBase = process.env.XDG_RUNTIME_DIR ?? `/run/user/${uid}`;
    return {
      config_dir: configDir,
      policy_file: `${configDir}/policy.yaml`,
      data_dir: dataDir,
      db_path: `${dataDir}/state.db`,
      runtime_dir: `${runtimeBase}/assistantd`,
      socket_path: this.socketPath ?? `${runtimeBase}/assistantd/control.sock`,
      telegram_token_path: `${configDir}/secrets/telegram_token`,
      api_token_path: `${configDir}/secrets/api_token`,
    };
  }

  /* ---------------- цикл ---------------- */

  private startLoop(): void {
    if (this.timer) return;
    this.timer = setInterval(() => {
      void this.tick();
    }, 1000);
    this.timer.unref?.();
  }

  async tick(force = false): Promise<{ skipped: boolean; fired: number; sent: number; retried: number; dead: number }> {
    if (this.ticking) return { skipped: true, fired: 0, sent: 0, retried: 0, dead: 0 };
    this.ticking = true;
    try {
      const lease = await this.renewLease();
      this.leaseHeld = lease;
      if (!lease && !force) return { skipped: true, fired: 0, sent: 0, retried: 0, dead: 0 };

      const empty = { skipped: false, fired: 0, sent: 0, retried: 0, dead: 0 };
      if (this.mode === "daemon") {
        this.ticks += 1;
        this.lastTickAt = formatUtc(this.clock.now());
        return empty;
      }

      const { fired, misfired } = await this.reminders.reconcileDue(50);
      const result = await this.outbox.processOnce(25);
      this.ticks += 1;
      this.lastTickAt = formatUtc(this.clock.now());
      this.wakeRequested = false;
      await this.store.metaSet("watchdog_ts", this.lastTickAt);
      if (this.ticks % 300 === 0) {
        this.lastHousekeepingAt = this.lastTickAt;
        await this.housekeeping.runOnce();
      }
      if (misfired > 0) {
        this.bus.publish({ kind: "tick", ts: this.lastTickAt, payload: { fired, misfired } });
      }
      return { skipped: false, fired, ...result };
    } finally {
      this.ticking = false;
      if (this.wakeRequested) queueMicrotask(() => void this.tick(true));
    }
  }

  /**
   * Один писатель состояния: lease в meta. Второй процесс панели не начнёт
   * дублировать доставку.
   */
  private async renewLease(): Promise<boolean> {
    const res = await renewLeaseInStore(this.store, this.workerId, this.clock.now().getTime());
    this.leaseStaleByMs = res.staleByMs;
    return res.held;
  }

  /**
   * Остановка в правильном порядке (фикс P0-2): сначала прекращаем тики и
   * дожидаемся текущей итерации, потом закрываем хранилище.
   */
  async shutdown(opts: { reason?: string } = {}): Promise<{ clean: boolean; waitedMs: number }> {
    const t0 = Date.now();
    this.stopped = true;
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
    // ждём завершения активного тика
    for (let i = 0; i < 50 && this.ticking; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    await this.store.metaSet("last_shutdown_clean", "1").catch(() => undefined);
    await this.audit
      .write({
        actor: "system",
        action: "daemon.stop",
        result: "ok",
        detail: opts.reason ?? "clean shutdown",
      })
      .catch(() => undefined);
    await this.store.close();
    return { clean: true, waitedMs: Date.now() - t0 };
  }

  /* ---------------- стартовая сверка ---------------- */

  private async startupReconciliation(): Promise<void> {
    const now = this.clock.now();
    const firstStarted = await this.store.metaGet("first_started_at");
    const lastClean = await this.store.metaGet("last_shutdown_clean");
    const prevWorker = await this.store.metaGet("last_worker");
    const wasUnclean = lastClean === "0" && firstStarted !== null;

    if (!firstStarted) await this.store.metaSet("first_started_at", formatUtc(now));
    await this.store.metaSet("last_shutdown_clean", "0");
    await this.store.metaSet("last_worker", this.workerId);

    const stored = await this.store.metaGet("policy_json");
    if (stored) {
      try {
        await this.applyPolicyDoc(JSON.parse(stored), { persist: false, actor: "system" });
      } catch (err) {
        if (!(err instanceof ConfigError)) throw err;
      }
    } else {
      this.policyHash = createHash("sha256").update(JSON.stringify(this.policy)).digest("hex").slice(0, 16);
    }

    await this.audit
      .write({
        actor: "system",
        action: "daemon.start",
        result: "ok",
        detail: `worker=${this.workerId} store=${this.storageKind} mode=${this.mode}`,
      })
      .catch(() => undefined);

    if (wasUnclean) {
      await this.enqueueAlert({
        text: `assistantd: перезапуск после сбоя (предыдущий процесс ${prevWorker ?? "unknown"})`,
        severity: "warning",
        dedupKey: `unclean-restart:${formatUtc(now).slice(0, 13)}`,
      });
    }

    if (this.mode === "embedded") {
      await this.reminders.reconcileDue(50).catch(() => undefined);
      await this.seedDemo();
    }
  }

  /** Первый запуск стенда: несколько напоминаний, включая просроченное (демо misfire). */
  private async seedDemo(): Promise<void> {
    const seeded = await this.store.metaGet("seeded");
    if (seeded === "1") return;
    await this.store.metaSet("seeded", "1");
    const counts = await this.store.reminderCounts();
    if (counts.total > 0) return;
    const base = this.clock.now().getTime();
    const seed: Array<[string, number]> = [
      ["Обновить docs/NEXT_STEPS.md", -180_000],
      ["Размяться и налить воды", 25_000],
      ["Проверить свободное место на разделе /", 150_000],
    ];
    for (const [text, offset] of seed) {
      await this.store.insertReminder({
        text,
        dueAt: formatUtc(new Date(base + offset)),
        createdAt: formatUtc(new Date(base - 600_000)),
        createdBy: "system",
      });
    }
    await this.reminders.reconcileDue(50);
  }

  async enqueueAlert(input: {
    text: string;
    severity: "info" | "warning" | "critical";
    dedupKey: string | null;
  }): Promise<number> {
    const nowIso = formatUtc(this.clock.now());
    let queued = 0;
    for (const channel of this.enabledChannels()) {
      const res = await this.store.enqueueOutbox({
        channel,
        reminderId: null,
        generation: null,
        dedupKey: input.dedupKey ? `${channel}:${input.dedupKey}` : null,
        text: input.text,
        severity: input.severity,
        nextAttemptAt: nowIso,
        createdAt: nowIso,
      });
      if (!res.deduped) queued += 1;
    }
    if (queued > 0) this.wakeRequested = true;
    return queued;
  }

  /* ---------------- диагностика ---------------- */

  async status(): Promise<Record<string, unknown>> {
    const reminders = await this.store.reminderCounts();
    const outbox = await this.store.outboxCounts();
    const now = this.clock.now();
    const watchdogRaw = await this.store.metaGet("watchdog_ts");
    return {
      version: VERSION,
      mode: this.mode,
      daemon_transport: this.mode === "daemon" ? this.daemonTransport : null,
      worker: this.workerId,
      lease_held: this.leaseHeld,
      started_at: formatUtc(this.startedAt),
      uptime_seconds: Math.round((now.getTime() - this.startedAt.getTime()) / 1000),
      storage: {
        kind: this.storageKind,
        note: this.storageNote,
        schema_version: await this.store.schemaVersion(),
        tables: (await this.store.listTables()).length,
        expected_tables: EXPECTED_TABLES.length,
      },
      scheduler: {
        ticks: this.ticks,
        last_tick_at: this.lastTickAt,
        tick_age_seconds: this.lastTickAt
          ? Math.max(0, Math.round((now.getTime() - new Date(this.lastTickAt).getTime()) / 1000))
          : null,
        last_housekeeping_at: this.lastHousekeepingAt,
      },
      counts: { reminders, outbox },
      channels: {
        desktop: this.policy.desktop.enabled,
        telegram: this.policy.telegram.enabled && this.telegramConfigured(),
        enabled: this.enabledChannels(),
        text_limit: this.policy.reminders.text_limit,
        effective_text_limit: Math.min(TEXT_LIMIT, this.policy.reminders.text_limit),
      },
      config: { hash: this.policyHash, error: this.configError },
      http: {
        enabled: this.policy.network.http.enabled,
        bind: this.policy.network.http.bind,
        port: this.policy.network.http.port,
        allowed_cidrs: this.policy.network.http.allowed_cidrs,
        max_failed_auth: this.policy.network.http.max_failed_auth,
        auth_window_seconds: this.policy.network.http.auth_window_seconds,
      },
      socket: {
        path: this.socketPath,
        reachable: this.socketReachable,
        env_required: Boolean(process.env.ASSISTANTD_WEB_TOKEN),
      },
      rpc: {
        url: this.rpcUrl,
        reachable: this.rpcReachable,
        token_configured: Boolean(this.rpcToken),
        error: this.rpcConfigError,
      },
      faults: this.fault,
    };
  }

  /** Транспорт боевого демона: HTTP JSON-RPC или legacy Unix-сокет; null — встроенное ядро. */
  daemonEndpoint(): DaemonEndpoint | null {
    if (this.mode !== "daemon") return null;
    if (this.daemonTransport === "http") {
      return {
        transport: "http",
        url: this.rpcUrl,
        token: this.rpcToken,
        socketPath: null,
        reachable: this.rpcReachable,
        error: this.rpcConfigError,
      };
    }
    if (this.daemonTransport === "socket" && this.socketPath) {
      return {
        transport: "socket",
        url: null,
        token: null,
        socketPath: this.socketPath,
        reachable: this.socketReachable,
        error: null,
      };
    }
    return null;
  }

  /**
   * Статус для GET /api/control и SSR. В режиме демона состояние отдаётся только
   * после проверки ASSISTANTD_WEB_TOKEN (fail-closed); до этого — транспортные
   * метаданные без данных демона (daemonLockedStatus).
   */
  async panelStatus(webToken: string | null): Promise<StatusSnapshot> {
    if (this.mode !== "daemon") return this.status() as unknown as StatusSnapshot;
    const endpoint = this.daemonEndpoint() ?? {
      transport: "http" as const,
      url: this.rpcUrl,
      token: null,
      socketPath: this.socketPath,
      reachable: this.rpcReachable,
      error: this.rpcConfigError,
    };
    if (!this.daemonEndpoint() || !this.verifyWebToken(webToken ?? "")) return daemonLockedStatus(endpoint);
    return daemonStatus(endpoint);
  }

  async doctor(): Promise<Array<{ name: string; ok: boolean; detail: string }>> {
    const checks: Array<{ name: string; ok: boolean; detail: string }> = [];

    checks.push({
      name: "config",
      ok: this.configError === null,
      detail: this.configError ? `ошибка: ${this.configError}` : `hash=${this.policyHash}`,
    });

    let tables: string[] = [];
    let schemaVersion = 0;
    try {
      tables = await this.store.listTables();
      schemaVersion = await this.store.schemaVersion();
      const missing = EXPECTED_TABLES.filter((t) => !tables.includes(t));
      checks.push({
        name: "database",
        ok: missing.length === 0,
        detail:
          missing.length === 0
            ? `${this.storageKind}, схема v${schemaVersion}, таблиц ${tables.length}/${EXPECTED_TABLES.length}`
            : `нет таблиц: ${missing.join(", ")}`,
      });
    } catch (err) {
      checks.push({ name: "database", ok: false, detail: (err as Error).message.slice(0, 160) });
    }

    for (const [name, transport] of this.transports) {
      const res = await transport.check();
      checks.push({ name: `channel_${name}`, ok: res.ok, detail: res.detail });
    }

    const outbox = await this.store.outboxCounts();
    checks.push({
      name: "outbox",
      ok: outbox.dead === 0,
      detail: `pending=${outbox.pending} sent=${outbox.sent} dead=${outbox.dead}`,
    });

    const due = await this.store.dueReminders(formatUtc(this.clock.now()), 5);
    checks.push({
      name: "scheduler",
      ok: this.ticks > 0,
      detail: `тиков ${this.ticks}, просрочено pending: ${due.length}, lease: ${this.leaseHeld ? this.workerId : "другой процесс"}`,
    });

    checks.push({
      name: "http_api",
      ok: true,
      detail: this.policy.network.http.enabled
        ? `включён на ${this.policy.network.http.bind}:${this.policy.network.http.port} (POST /api/rpc), bearer-токен ${this.apiToken.length} симв.`
        : "disabled (network.http.enabled=false)",
    });

    checks.push({
      name: this.daemonTransport === "http" ? "http_jsonrpc" : "unix_socket",
      ok: this.daemonTransport === "http"
        ? Boolean(this.rpcReachable) && this.rpcConfigError === null
        : this.socketPath === null
          ? true
          : Boolean(this.socketReachable),
      detail: this.rpcConfigError
        ? this.rpcConfigError
        : this.daemonTransport === "http"
          ? `ASSISTANTD_RPC_URL=${this.rpcUrl}: ${this.rpcReachable ? "доступен" : "недоступен"}` +
            (this.rpcToken ? " (токен задан)" : " (ASSISTANTD_RPC_TOKEN не задан)")
        : this.socketPath
          ? `${this.socketPath}: ${this.socketReachable ? "доступен" : "недоступен"}`
          : "ASSISTANTD_RPC_URL и ASSISTANTD_SOCKET не заданы — работает встроенное ядро",
    });

    checks.push({
      name: "paths",
      ok: true,
      detail: Object.entries(this.paths())
        .map(([k, v]) => `${k}=${v}`)
        .join(" "),
    });

    const auditCount = await this.store.countAudit();
    checks.push({
      name: "retention",
      ok: true,
      detail: `audit=${auditCount} записей, лимиты: events ${this.policy.retention.events_days}д, audit ${this.policy.retention.audit_days}д, outbox(sent) ${this.policy.retention.outbox_sent_days}д`,
    });

    return checks;
  }

  async setFault(channel: keyof FaultInjection, value: boolean, actor: string): Promise<FaultInjection> {
    this.fault[channel] = value;
    await this.audit.write({
      actor,
      action: "system.fault_injection",
      result: "ok",
      args: { channel, value },
      detail: value ? "канал будет возвращать retryable-ошибку" : "нормальный режим",
    });
    return { ...this.fault };
  }

  verifyApiToken(candidate: string): boolean {
    const a = Buffer.from(candidate ?? "");
    const b = Buffer.from(this.apiToken);
    if (a.length !== b.length) {
      // сравнение той же длины, чтобы не выдавать длину токена через время ответа
      timingSafeEqual(b, b);
      return false;
    }
    return timingSafeEqual(a, b);
  }

  verifyWebToken(candidate: string): boolean {
    const expected = (process.env.ASSISTANTD_WEB_TOKEN ?? "").trim();
    if (expected.length < 32) return false;
    return constantTimeEquals(candidate ?? "", expected);
  }

  /* ---------------- JSON-RPC ---------------- */

  private registerMethods(): void {
    const d = this.dispatcher;

    d.register("system.status", () => this.status());
    d.register("system.methods", () => this.dispatcher.methods_());
    d.register("system.paths", () => this.paths());
    d.register("doctor", () => this.doctor());
    d.register("reminders.list", (p) =>
      this.reminders.list({
        status: (p.status as never) ?? "all",
        search: typeof p.search === "string" ? p.search : undefined,
        limit: typeof p.limit === "number" ? p.limit : undefined,
      }),
    );
    d.register(
      "reminders.add",
      async (p, ctx) => {
        const at = typeof p.at === "string" ? p.at : null;
        // `after` — обратная совместимость со старым срезом CLI: after → in
        const inRaw =
          typeof p.in === "string" ? p.in : typeof p.after === "string" ? p.after : null;
        return this.reminders.add({
          text: p.text,
          at,
          in: inRaw,
          actor: ctx.actor,
          actorId: ctx.actorId ?? null,
        });
      },
      { mutating: true },
    );
    d.register(
      "reminders.done",
      async (p, ctx) => this.reminders.done(needId(p.id), ctx.actor, ctx.actorId ?? null),
      { mutating: true },
    );
    d.register(
      "reminders.cancel",
      async (p, ctx) => this.reminders.cancel(needId(p.id), ctx.actor, ctx.actorId ?? null),
      { mutating: true },
    );
    d.register(
      "reminders.snooze",
      async (p, ctx) => {
        const minutes = Number(p.minutes ?? p.after ?? 5);
        return this.reminders.snooze(needId(p.id), minutes, ctx.actor, ctx.actorId ?? null);
      },
      { mutating: true },
    );
    d.register("outbox.list", (p) =>
      this.store.listOutbox({
        status: (p.status as never) ?? "all",
        limit: typeof p.limit === "number" ? p.limit : 50,
      }),
    );
    d.register("outbox.retry", async (p, ctx) => {
      const row = await this.outbox.retryNow(needId(p.id));
      await this.audit.write({
        actor: ctx.actor,
        action: "outbox.retry_manual",
        target: String(p.id),
        result: "ok",
      });
      return row;
    }, { mutating: true });
    d.register("audit.list", (p) =>
      this.audit.list({
        limit: typeof p.limit === "number" ? p.limit : 100,
        action: typeof p.action === "string" ? p.action : undefined,
        actor: typeof p.actor === "string" ? p.actor : undefined,
        reminderId: typeof p.reminder_id === "number" ? p.reminder_id : undefined,
        search: typeof p.search === "string" ? p.search : undefined,
      }),
    );
    d.register("events.list", (p) => this.store.listEvents(typeof p.limit === "number" ? p.limit : 50));
    d.register("config.get", () => ({
      policy: this.policy,
      hash: this.policyHash,
      error: this.configError,
      defaults: DEFAULT_POLICY,
    }));
    d.register(
      "config.apply",
      async (p, ctx) => {
        const doc = p.policy ?? p;
        await this.applyPolicyDoc(doc, { persist: true, actor: ctx.actor });
        return { hash: this.policyHash, policy: this.policy };
      },
      { mutating: true },
    );
    d.register(
      "config.reload",
      async (_p, ctx) => {
        const stored = await this.store.metaGet("policy_json");
        if (!stored) throw new RpcError(RPC_CODES.NOT_FOUND, "сохранённой конфигурации нет — действуют значения по умолчанию");
        await this.applyPolicyDoc(JSON.parse(stored), { persist: false, actor: ctx.actor });
        return { hash: this.policyHash, policy: this.policy };
      },
      { mutating: true },
    );
    d.register("housekeeping.run", async (_p, ctx) => {
      const res = await this.housekeeping.runOnce();
      this.lastHousekeepingAt = formatUtc(this.clock.now());
      await this.audit.write({ actor: ctx.actor, action: "housekeeping.run", result: "ok", args: res });
      return res;
    }, { mutating: true });
    d.register(
      "system.fault",
      async (p, ctx) => {
        const channel = String(p.channel) as keyof FaultInjection;
        if (channel !== "desktop" && channel !== "telegram") {
          throw new RpcError(RPC_CODES.INVALID_PARAMS, "channel: desktop | telegram");
        }
        return this.setFault(channel, Boolean(p.enabled), ctx.actor);
      },
      { mutating: true },
    );
    d.register(
      "system.simulate",
      async (p, ctx) => {
        const kind = String(p.kind ?? "");
        if (kind === "missed_reminders") {
          const count = Math.min(Number(p.count ?? 2), 5);
          const now = this.clock.now();
          const created: number[] = [];
          for (let i = 0; i < count; i += 1) {
            const row = await this.store.insertReminder({
              text: `Демо: просроченное напоминание №${i + 1}`,
              dueAt: formatUtc(new Date(now.getTime() - (5 + i) * 60_000)),
              createdAt: formatUtc(new Date(now.getTime() - 20 * 60_000)),
              createdBy: ctx.actor,
            });
            created.push(row.id);
          }
          await this.audit.write({
            actor: ctx.actor,
            action: "system.simulate",
            result: "ok",
            detail: `missed_reminders: ${created.join(",")}`,
          });
          const res = await this.reminders.reconcileDue(50);
          return { created, fired: res.fired, misfired: res.misfired };
        }
        if (kind === "clock_jump") {
          const seconds = Math.min(Math.max(Number(p.seconds ?? 0), 0), 86_400);
          const pending = await this.store.listReminders({ status: "pending", limit: 50 });
          let moved = 0;
          for (const row of pending) {
            const due = new Date(row.dueAt).getTime() - seconds * 1000;
            await this.store.updateReminder(row.id, { dueAt: formatUtc(new Date(due)) });
            moved += 1;
          }
          const res = await this.reminders.reconcileDue(50);
          return { moved, fired: res.fired, misfired: res.misfired };
        }
        throw new RpcError(RPC_CODES.INVALID_PARAMS, "kind: missed_reminders | clock_jump");
      },
      { mutating: true },
    );
    d.register("system.api_token", async (_p, ctx) => {
      if (!isLoopbackIp(ctx.peerIp ?? "")) {
        throw new RpcError(RPC_CODES.POLICY_DENIED, "токен API доступен только из loopback-панели");
      }
      await this.audit.write({
        actor: ctx.actor,
        action: "system.api_token",
        result: "ok",
        detail: "токен выдан панели (раскрытие секрета залогировано, значение — нет)",
      });
      return {
        token: this.apiToken,
        source: (await this.store.metaGet("api_token_source")) ?? "unknown",
        note: "хранится в памяти вкладки; в БД и аудит значение не пишется",
      };
    });
    d.register("system.probe", async (p, ctx) => {
      const path = typeof p.path === "string" && p.path.startsWith("/") ? p.path : this.socketPath;
      if (!path) {
        return { available: false, detail: "путь не задан: укажите абсолютный путь к control.sock" };
      }
      const available = await socketAvailable(path, 1200);
      let version: string | null = null;
      let error: string | null = null;
      if (available) {
        try {
          const result = (await socketCall(path, { jsonrpc: "2.0", id: "probe", method: "system.status" })) as {
            version?: string;
          };
          version = result?.version ?? null;
        } catch (err) {
          error = err instanceof Error ? err.message : String(err);
        }
      }
      await this.audit.write({
        actor: ctx.actor,
        action: "system.probe",
        target: path,
        result: available && !error ? "ok" : "error",
        detail: error ?? (available ? `демон отвечает, version=${version ?? "?"}` : "сокет недоступен"),
      });
      return { available, version, error, path };
    });
    d.register("system.selftest", async (_p, ctx) => {
      const { runSelftests } = await import("./selftest");
      const result = await runSelftests();
      await this.audit.write({
        actor: ctx.actor,
        action: "system.selftest",
        result: result.failed === 0 ? "ok" : "error",
        detail: `${result.passed}/${result.total} проверок`,
      });
      return result;
    });
    d.register(
      "system.shutdown",
      async (_p, ctx) => {
        const res = await this.shutdown({ reason: `rpc ${ctx.transport}` });
        g.__assistantdEngine = undefined;
        g.__assistantdEnginePromise = undefined;
        return res;
      },
      { mutating: true },
    );
    d.register("system.alert", async (p, ctx) => {
      const text = typeof p.text === "string" ? p.text.trim() : "";
      if (!text) throw new RpcError(RPC_CODES.INVALID_PARAMS, "text обязателен");
      return { queued: await this.enqueueAlert({ text, severity: (p.severity as never) ?? "info", dedupKey: null }) };
    }, { mutating: true });
  }

  async call(method: string, params: Record<string, unknown>, ctx: RpcContext): Promise<unknown> {
    return this.dispatcher.call(method, params, ctx);
  }

  async handleRaw(raw: string, ctx: RpcContext) {
    return this.dispatcher.handleRaw(raw, ctx);
  }
}

function needId(value: unknown): number {
  const id = typeof value === "number" ? value : Number(value);
  if (!Number.isInteger(id) || id <= 0) throw new RpcError(RPC_CODES.INVALID_PARAMS, "id: положительное целое");
  return id;
}

function constantTimeEquals(a: string, b: string): boolean {
  const ba = Buffer.from(a);
  const bb = Buffer.from(b);
  if (ba.length !== bb.length) {
    timingSafeEqual(bb, bb);
    return false;
  }
  return timingSafeEqual(ba, bb);
}

export function telegramToken(): string | null {
  const fromEnv = process.env.TELEGRAM_BOT_TOKEN?.trim();
  if (fromEnv) return fromEnv;
  return null;
}

export function getEngine(): Promise<Engine> {
  return Engine.instance();
}

/** Тестовый шов: остановить текущий движок (таймеры и хранилище) и забыть синглтон. */
export async function resetEngineForTests(): Promise<void> {
  const old = g.__assistantdEngine;
  g.__assistantdEngine = undefined;
  g.__assistantdEnginePromise = undefined;
  if (old) await old.shutdown({ reason: "tests" });
}

export function redactForLog(value: unknown): unknown {
  return redactArgs(value);
}
