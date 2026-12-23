import { describe, expect, it } from "vitest";
import { REDACTED, isSecretKey, redactArgs, redactText } from "@/lib/rpc";

describe("secret redaction", () => {
  it("replaces a value under a secret-looking key, at any depth", () => {
    const out = redactArgs({
      token: "abc",
      nested: { api_key: "xyz", password: "p", list: [{ authorization: "Bearer q" }] },
      text: "обычный текст",
      count: 3,
    });
    expect(out).toEqual({
      token: REDACTED,
      nested: { api_key: REDACTED, password: REDACTED, list: [{ authorization: REDACTED }] },
      text: "обычный текст",
      count: 3,
    });
  });

  it("knows the secret-looking keys by name", () => {
    for (const key of ["token", "api_token", "telegram_token", "password", "passwd", "api_key", "apiKey", "authorization", "Cookie"]) {
      expect(isSecretKey(key)).toBe(true);
    }
    expect(isSecretKey("text")).toBe(false);
    expect(isSecretKey("allowed_user_ids")).toBe(false);
  });

  it("redacts secret-looking values inside ordinary strings", () => {
    const text = "бот 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ012345 и заголовок Bearer eyJhbGciOiJIUzI1NiJ9";
    const out = redactText(text);
    expect(out).not.toContain("ABCDEFGHIJKLMNOPQRSTUVWXYZ012345");
    expect(out).not.toContain("eyJhbGciOiJIUzI1NiJ9");
    expect(out).toContain("бот");
    expect(out.match(/\[redacted\]/g)?.length).toBeGreaterThanOrEqual(2);
    expect(redactText("x".repeat(40))).toBe(REDACTED); // длинный токен, похожий на случайный, сам по себе
  });

  it("truncates a long text to 480 characters plus an ellipsis", () => {
    const out = redactText("a ".repeat(400));
    expect(out.length).toBe(481);
    expect(out.endsWith("…")).toBe(true);
  });

  it("collapses a too-deep structure instead of walking it", () => {
    let deep: unknown = "value";
    for (let i = 0; i < 8; i += 1) deep = { child: deep };
    expect(JSON.stringify(redactArgs(deep))).toContain(REDACTED);
  });

  it("leaves numbers, booleans and null as they are", () => {
    expect(redactArgs({ n: 7, b: true, z: null })).toEqual({ n: 7, b: true, z: null });
  });
});
