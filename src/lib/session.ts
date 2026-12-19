import { cookies } from "next/headers";
import { randomUUID } from "node:crypto";

export const SESSION_COOKIE = "assistant-preview";

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[123456789a-f]{3}$/i;

export function isUuid(value: string | undefined | null): value is string {
  return Boolean(value && UUID_RE.test(value));
}

/**
 * Фикс замечания P1-12: битая cookie не должна превращаться в общую ошибку —
 * значение проверяется как UUID и при необходимости заменяется свежим.
 */
export async function ensureSession(): Promise<{ sessionId: string; created: boolean }> {
  const store = await cookies();
  const existing = store.get(SESSION_COOKIE)?.value;
  if (isUuid(existing)) return { sessionId: existing, created: false };
  const sessionId = randomUUID();
  store.set(SESSION_COOKIE, sessionId, {
    path: "/",
    httpOnly: true,
    sameSite: "lax",
    maxAge: 60 * 60 * 24 * 365,
  });
  return { sessionId, created: true };
}
