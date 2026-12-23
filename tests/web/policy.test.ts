import { describe, expect, it } from "vitest";
import {
  ConfigError,
  DEFAULT_POLICY,
  assertValidId,
  ipInCidr,
  isCidr,
  isValidDuration,
  normalizeClientIp,
  validatePolicy,
} from "@/core/policy";

describe("policy validation (extra=forbid)", () => {
  it("an empty document gives the defaults and no errors", () => {
    const { policy, errors } = validatePolicy({});
    expect(errors).toEqual([]);
    expect(policy).toEqual(DEFAULT_POLICY);
  });

  it("the root must be an object", () => {
    for (const bad of [null, [], "x", 3]) {
      expect(validatePolicy(bad).errors).toEqual(["корень документа должна быть объектом"]);
    }
  });

  it("refuses an unknown field of the root and names it", () => {
    expect(validatePolicy({ unknown_field: 1 }).errors).toEqual([
      "неизвестное поле «unknown_field» (extra=forbid)",
    ]);
  });

  it("refuses an unknown field in every nested section", () => {
    const cases: Array<[Record<string, unknown>, string]> = [
      [{ telegram: { enabled: true, allowed_user_ids: [1], junk: 1 } }, "telegram.junk"],
      [{ desktop: { enabled: true, colour: "red" } }, "desktop.colour"],
      [{ network: { foo: {} } }, "network.foo"],
      [{ network: { http: { enabled: false, extra: 1 } } }, "network.http.extra"],
      [{ outbox: { max_attempts: 3, wait: 1 } }, "outbox.wait"],
      [{ reminders: { text_limit: 100, x: 1 } }, "reminders.x"],
      [{ retention: { events_days: 1, bogus: 2 } }, "retention.bogus"],
    ];
    for (const [doc, path] of cases) {
      const { errors } = validatePolicy(doc);
      expect(errors).toContain(`неизвестное поле «${path}» (extra=forbid)`);
    }
  });

  it("a section must be an object", () => {
    expect(validatePolicy({ telegram: [] }).errors).toContain("секция «telegram» должна быть объектом");
    expect(validatePolicy({ network: { http: "on" } }).errors).toContain("network.http должен быть объектом");
  });

  it("telegram.enabled needs a non-empty allowed_user_ids of integers", () => {
    expect(validatePolicy({ telegram: { enabled: true } }).errors).toContain(
      "telegram.enabled требует непустого allowed_user_ids",
    );
    expect(validatePolicy({ telegram: { enabled: true, allowed_user_ids: ["1"] } }).errors).toContain(
      "telegram.allowed_user_ids — массив целых user_id",
    );
    expect(validatePolicy({ telegram: { enabled: true, allowed_user_ids: [42] } }).errors).toEqual([]);
  });

  it("network.http.enabled needs a non-empty list of valid CIDRs", () => {
    expect(validatePolicy({ network: { http: { enabled: true, allowed_cidrs: [] } } }).errors).toContain(
      "network.http.enabled требует непустого allowed_cidrs",
    );
    expect(validatePolicy({ network: { http: { allowed_cidrs: ["127.0.0.1/32", "not-a-cidr"] } } }).errors).toContain(
      "network.http.allowed_cidrs — массив корректных CIDR (IPv4/IPv6)",
    );
    expect(validatePolicy({ network: { http: { enabled: true, allowed_cidrs: ["127.0.0.1/32"] } } }).errors).toEqual([]);
  });

  it("checks the bounds and the types of numbers and booleans", () => {
    expect(validatePolicy({ network: { http: { port: 70000 } } }).errors).toContain(
      "поле «network.http.port» не больше 65535",
    );
    expect(validatePolicy({ network: { http: { port: 0 } } }).errors).toContain(
      "поле «network.http.port» не меньше 1",
    );
    expect(validatePolicy({ network: { http: { port: 1.5 } } }).errors).toContain(
      "поле «network.http.port» должно быть целым числом",
    );
    expect(validatePolicy({ network: { http: { max_failed_auth: 0 } } }).errors).toContain(
      "поле «network.http.max_failed_auth» не меньше 1",
    );
    expect(validatePolicy({ network: { http: { auth_window_seconds: 1 } } }).errors).toContain(
      "поле «network.http.auth_window_seconds» не меньше 5",
    );
    expect(validatePolicy({ outbox: { backoff_start_seconds: 100, backoff_max_seconds: 10 } }).errors).toContain(
      "outbox.backoff_max_seconds не меньше backoff_start_seconds",
    );
    expect(validatePolicy({ reminders: { text_limit: 5000 } }).errors).toContain(
      "поле «reminders.text_limit» не больше 4096",
    );
    expect(validatePolicy({ retention: { events_days: 0 } }).errors).toContain(
      "поле «retention.events_days» не меньше 1",
    );
    expect(validatePolicy({ watchdog_interval_seconds: 0 }).errors).toContain(
      "поле «watchdog_interval_seconds» не меньше 1",
    );
    expect(validatePolicy({ desktop: { enabled: "yes" } }).errors).toContain(
      "поле «desktop.enabled» должно быть булевым",
    );
  });

  it("a valid document is copied into a complete policy", () => {
    const { policy, errors } = validatePolicy({ desktop: { enabled: false }, retention: { audit_days: 30 } });
    expect(errors).toEqual([]);
    expect(policy.desktop.enabled).toBe(false);
    expect(policy.retention.audit_days).toBe(30);
    expect(policy.retention.events_days).toBe(DEFAULT_POLICY.retention.events_days);
    expect(DEFAULT_POLICY.desktop.enabled).toBe(true); // значения по умолчанию не тронуты
  });
});

describe("CIDR and identifiers", () => {
  it("matches addresses against a network", () => {
    expect(ipInCidr("127.0.0.1", "127.0.0.0/8")).toBe(true);
    expect(ipInCidr("10.1.2.3", "127.0.0.0/8")).toBe(false);
    expect(ipInCidr("::1", "::1/128")).toBe(true);
    expect(ipInCidr("10.0.0.1", "not-a-cidr")).toBe(false);
    expect(isCidr("127.0.0.1/32")).toBe(true);
    expect(isCidr("::1/128")).toBe(true);
    expect(isCidr("127.0.0.1/33")).toBe(false);
    expect(isCidr("nope")).toBe(false);
    expect(isCidr(42)).toBe(false);
  });

  it("unwraps an IPv4-mapped IPv6 address and names an empty one", () => {
    expect(normalizeClientIp("::ffff:127.0.0.1")).toBe("127.0.0.1");
    expect(normalizeClientIp("127.0.0.1, 10.0.0.1")).toBe("127.0.0.1");
    expect(normalizeClientIp(null)).toBe("unknown");
  });

  it("checks identifiers and durations", () => {
    expect(() => assertValidId("disk-root")).not.toThrow();
    expect(() => assertValidId("Bad Id")).toThrow(ConfigError);
    expect(isValidDuration("30s")).toBe(true);
    expect(isValidDuration("1w")).toBe(false);
  });
});
