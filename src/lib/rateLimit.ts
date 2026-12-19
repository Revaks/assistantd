const buckets = new Map<string, { hits: number; resetAt: number }>();

export interface LimiterVerdict {
  allowed: boolean;
  remaining: number;
  retryAfterSeconds: number;
}

/**
 * Скользящее окно по ключу. Используется для лимита неудачных попыток
 * аутентификации HTTP API (спека §10.5) и для защиты панелей.
 */
export function consume(key: string, limit: number, windowMs: number): LimiterVerdict {
  const now = Date.now();
  const entry = buckets.get(key);
  if (!entry || entry.resetAt <= now) {
    buckets.set(key, { hits: 1, resetAt: now + windowMs });
    return { allowed: true, remaining: Math.max(0, limit - 1), retryAfterSeconds: 0 };
  }
  entry.hits += 1;
  if (entry.hits > limit) {
    return {
      allowed: false,
      remaining: 0,
      retryAfterSeconds: Math.max(1, Math.ceil((entry.resetAt - now) / 1000)),
    };
  }
  return { allowed: true, remaining: limit - entry.hits, retryAfterSeconds: 0 };
}

/** Проверка «заблокирован ли ключ», без увеличения счётчика. */
export function blocked(key: string, limit: number): { blocked: boolean; retryAfterSeconds: number } {
  const entry = buckets.get(key);
  if (!entry || entry.resetAt <= Date.now()) return { blocked: false, retryAfterSeconds: 0 };
  if (entry.hits < limit) return { blocked: false, retryAfterSeconds: 0 };
  return { blocked: true, retryAfterSeconds: Math.max(1, Math.ceil((entry.resetAt - Date.now()) / 1000)) };
}

export function resetBucket(key: string): void {
  buckets.delete(key);
}

export function bucketSize(): number {
  return buckets.size;
}
