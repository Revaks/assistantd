/**
 * Конфигурация/policy (спека §5.1–§5.2, план Task 2).
 *
 * Поведение, как в Python-плане: неизвестные поля запрещены (extra=forbid),
 * валидируется весь документ, при ошибке reload сохраняется last-known-good,
 * тексты ошибок не содержат секретов.
 */

export class ConfigError extends Error {
  readonly errors: string[];
  constructor(errors: string[]) {
    super(errors.join("; ") || "конфигурация невалидна");
    this.name = "ConfigError";
    this.errors = errors;
  }
}

export interface RetentionConfig {
  events_days: number;
  runs_days: number;
  audit_days: number;
  outbox_sent_days: number;
  processed_messages_days: number;
}

export interface PolicyConfig {
  telegram: { enabled: boolean; allowed_user_ids: number[] };
  desktop: { enabled: boolean };
  network: {
    http: {
      enabled: boolean;
      bind: string;
      port: number;
      allowed_cidrs: string[];
      max_failed_auth: number;
      auth_window_seconds: number;
    };
  };
  outbox: { max_attempts: number; backoff_start_seconds: number; backoff_max_seconds: number };
  reminders: { text_limit: number; misfire_grace_seconds: number; max_per_page: number };
  retention: RetentionConfig;
  watchdog_interval_seconds: number;
  dry_run: boolean;
}

export const DEFAULT_POLICY: PolicyConfig = {
  telegram: { enabled: false, allowed_user_ids: [] },
  desktop: { enabled: true },
  network: {
    http: {
      enabled: false,
      bind: "127.0.0.1",
      port: 8787,
      allowed_cidrs: ["127.0.0.1/32", "::1/128", "100.64.0.0/10", "172.16.0.0/12"],
      max_failed_auth: 10,
      auth_window_seconds: 300,
    },
  },
  outbox: { max_attempts: 10, backoff_start_seconds: 5, backoff_max_seconds: 3600 },
  reminders: { text_limit: 4096, misfire_grace_seconds: 60, max_per_page: 50 },
  retention: {
    events_days: 30,
    runs_days: 90,
    audit_days: 180,
    outbox_sent_days: 7,
    processed_messages_days: 7,
  },
  watchdog_interval_seconds: 20,
  dry_run: false,
};

const DURATION_RE = /^\d+[smhd]$/;
const ID_RE = /^[a-z][a-z0-9_-]{1,63}$/;

/** Валидация с семантикой extra=forbid: возвращает список ошибок, не бросает. */
export function validatePolicy(input: unknown): { policy: PolicyConfig; errors: string[] } {
  const errors: string[] = [];
  if (typeof input !== "object" || input === null || Array.isArray(input)) {
    return { policy: DEFAULT_POLICY, errors: ["корень документа должна быть объектом"] };
  }
  const root = input as Record<string, unknown>;

  const known = new Set([
    "telegram",
    "desktop",
    "network",
    "outbox",
    "reminders",
    "retention",
    "watchdog_interval_seconds",
    "dry_run",
  ]);
  for (const key of Object.keys(root)) {
    if (!known.has(key)) errors.push(`неизвестное поле «${key}» (extra=forbid)`);
  }

  const base = structuredClone(DEFAULT_POLICY);

  const section = (name: string): Record<string, unknown> | null => {
    const v = root[name];
    if (v === undefined) return {};
    if (typeof v !== "object" || v === null || Array.isArray(v)) {
      errors.push(`секция «${name}» должна быть объектом`);
      return null;
    }
    return v as Record<string, unknown>;
  };

  const checkKeys = (obj: Record<string, unknown> | null, allowed: string[], path: string): void => {
    if (!obj) return;
    for (const key of Object.keys(obj)) {
      if (!allowed.includes(key)) errors.push(`неизвестное поле «${path}.${key}» (extra=forbid)`);
    }
  };

  const bool = (
    obj: Record<string, unknown> | null,
    key: string,
    current: boolean,
    path: string,
  ): boolean => {
    if (!obj || obj[key] === undefined) return current;
    if (typeof obj[key] !== "boolean") {
      errors.push(`поле «${path}» должно быть булевым`);
      return current;
    }
    return obj[key] as boolean;
  };

  const num = (
    obj: Record<string, unknown> | null,
    key: string,
    current: number,
    path: string,
    bounds: { min?: number; max?: number } = {},
  ): number => {
    if (!obj || obj[key] === undefined) return current;
    const v = obj[key];
    if (typeof v !== "number" || !Number.isFinite(v) || !Number.isInteger(v)) {
      errors.push(`поле «${path}» должно быть целым числом`);
      return current;
    }
    if (bounds.min !== undefined && v < bounds.min) errors.push(`поле «${path}» не меньше ${bounds.min}`);
    if (bounds.max !== undefined && v > bounds.max) errors.push(`поле «${path}» не больше ${bounds.max}`);
    return v;
  };

  const tg = section("telegram");
  checkKeys(tg, ["enabled", "allowed_user_ids"], "telegram");
  base.telegram.enabled = bool(tg, "enabled", base.telegram.enabled, "telegram.enabled");
  if (tg && tg.allowed_user_ids !== undefined) {
    const ids = tg.allowed_user_ids;
    if (!Array.isArray(ids) || ids.some((i) => typeof i !== "number" || !Number.isInteger(i))) {
      errors.push("telegram.allowed_user_ids — массив целых user_id");
    } else {
      base.telegram.allowed_user_ids = ids as number[];
    }
  }
  if (base.telegram.enabled && base.telegram.allowed_user_ids.length === 0) {
    errors.push("telegram.enabled требует непустого allowed_user_ids");
  }

  const dt = section("desktop");
  checkKeys(dt, ["enabled"], "desktop");
  base.desktop.enabled = bool(dt, "enabled", base.desktop.enabled, "desktop.enabled");

  const net = section("network");
  checkKeys(net, ["http"], "network");
  let http: Record<string, unknown> | null = {};
  if (net && net.http !== undefined) {
    if (typeof net.http !== "object" || net.http === null || Array.isArray(net.http)) {
      errors.push("network.http должен быть объектом");
      http = null;
    } else {
      http = net.http as Record<string, unknown>;
      checkKeys(http, [
        "enabled",
        "bind",
        "port",
        "allowed_cidrs",
        "max_failed_auth",
        "auth_window_seconds",
      ], "network.http");
    }
  }
  if (http) {
    base.network.http.enabled = bool(http, "enabled", base.network.http.enabled, "network.http.enabled");
    base.network.http.bind =
      typeof http.bind === "string" && http.bind ? http.bind : http.bind !== undefined ? (errors.push("network.http.bind — строка"), base.network.http.bind) : base.network.http.bind;
    base.network.http.port = num(http, "port", base.network.http.port, "network.http.port", {
      min: 1,
      max: 65535,
    });
    base.network.http.max_failed_auth = num(
      http,
      "max_failed_auth",
      base.network.http.max_failed_auth,
      "network.http.max_failed_auth",
      { min: 1, max: 1000 },
    );
    base.network.http.auth_window_seconds = num(
      http,
      "auth_window_seconds",
      base.network.http.auth_window_seconds,
      "network.http.auth_window_seconds",
      { min: 5, max: 86400 },
    );
    if (http.allowed_cidrs !== undefined) {
      const list = http.allowed_cidrs;
      if (!Array.isArray(list) || list.some((c) => typeof c !== "string" || !isCidr(c))) {
        errors.push("network.http.allowed_cidrs — массив корректных CIDR (IPv4/IPv6)");
      } else {
        base.network.http.allowed_cidrs = list as string[];
      }
    }
    if (base.network.http.enabled && base.network.http.allowed_cidrs.length === 0) {
      errors.push("network.http.enabled требует непустого allowed_cidrs");
    }
  }

  const ob = section("outbox");
  checkKeys(ob, ["max_attempts", "backoff_start_seconds", "backoff_max_seconds"], "outbox");
  base.outbox.max_attempts = num(ob, "max_attempts", base.outbox.max_attempts, "outbox.max_attempts", {
    min: 1,
    max: 100,
  });
  base.outbox.backoff_start_seconds = num(
    ob,
    "backoff_start_seconds",
    base.outbox.backoff_start_seconds,
    "outbox.backoff_start_seconds",
    { min: 1, max: 3600 },
  );
  base.outbox.backoff_max_seconds = num(
    ob,
    "backoff_max_seconds",
    base.outbox.backoff_max_seconds,
    "outbox.backoff_max_seconds",
    { min: 1, max: 86400 },
  );
  if (base.outbox.backoff_max_seconds < base.outbox.backoff_start_seconds) {
    errors.push("outbox.backoff_max_seconds не меньше backoff_start_seconds");
  }

  const rm = section("reminders");
  checkKeys(rm, ["text_limit", "misfire_grace_seconds", "max_per_page"], "reminders");
  base.reminders.text_limit = num(
    rm,
    "text_limit",
    base.reminders.text_limit,
    "reminders.text_limit",
    { min: 1, max: 4096 },
  );
  base.reminders.misfire_grace_seconds = num(
    rm,
    "misfire_grace_seconds",
    base.reminders.misfire_grace_seconds,
    "reminders.misfire_grace_seconds",
    { min: 0, max: 86400 },
  );
  base.reminders.max_per_page = num(rm, "max_per_page", base.reminders.max_per_page, "reminders.max_per_page", {
    min: 1,
    max: 200,
  });

  const rt = section("retention");
  checkKeys(rt, Object.keys(base.retention), "retention");
  for (const key of Object.keys(base.retention) as Array<keyof RetentionConfig>) {
    base.retention[key] = num(rt, key, base.retention[key], `retention.${key}`, { min: 1, max: 3650 });
  }

  base.watchdog_interval_seconds = num(
    root,
    "watchdog_interval_seconds",
    base.watchdog_interval_seconds,
    "watchdog_interval_seconds",
    { min: 1, max: 600 },
  );
  base.dry_run = bool(root, "dry_run", base.dry_run, "dry_run");

  return { policy: base, errors };
}

export function assertValidId(value: string): void {
  if (!ID_RE.test(value)) {
    throw new ConfigError([
      `идентификатор «${value}»: ожидается ^[a-z][a-z0-9_-]{1,63}$`,
    ]);
  }
}

export function isValidDuration(value: string): boolean {
  return DURATION_RE.test(value);
}

/* ---------- CIDR ---------- */

export function parseIp(value: string): number[] | null {
  const v4 = value.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const parts = v4.slice(1).map(Number);
    if (parts.some((p) => p > 255)) return null;
    return parts;
  }
  if (!value.includes(":")) return null;
  // IPv6 → 16 байт
  const [head, tail] = value.split("::");
  const expand = (s: string): number[][] =>
    s
      .split(":")
      .filter(Boolean)
      .map((grp) => [parseInt(grp.slice(0, 4), 16) >> 8, parseInt(grp.slice(0, 4), 16) & 0xff]);
  if (value.includes("::")) {
    const left = expand(head ?? "");
    const right = expand(tail ?? "");
    const missing = 8 - left.length - right.length;
    if (missing < 0) return null;
    return [...left, ...Array.from({ length: missing }, () => [0, 0]).flat(), ...right].flat();
  }
  const groups = value.split(":");
  if (groups.length !== 8) return null;
  return groups.map((g) => [parseInt(g, 16) >> 8, parseInt(g, 16) & 0xff]).flat();
}

export function isCidr(value: unknown): boolean {
  if (typeof value !== "string") return false;
  const [ip, prefix] = value.split("/");
  if (!prefix) return parseIp(ip) !== null;
  const bits = parseIp(ip);
  const p = Number(prefix);
  return bits !== null && Number.isInteger(p) && p >= 0 && p <= bits.length * 8;
}

export function ipInCidr(ip: string, cidr: string): boolean {
  const [network, prefix] = cidr.split("/");
  const a = parseIp(ip);
  const b = parseIp(network);
  if (!a || !b || a.length !== b.length) return false;
  const bits = prefix === undefined ? a.length * 8 : Number(prefix);
  let remaining = bits;
  for (let i = 0; i < a.length && remaining > 0; i += 1) {
    const take = Math.min(8, remaining);
    const mask = take === 8 ? 0xff : (0xff << (8 - take)) & 0xff;
    if ((a[i] & mask) !== (b[i] & mask)) return false;
    remaining -= take;
  }
  return true;
}

export function normalizeClientIp(value: string | null | undefined): string {
  const raw = (value ?? "").split(",")[0].trim();
  if (raw.startsWith("::ffff:")) return raw.slice(7);
  return raw || "unknown";
}
