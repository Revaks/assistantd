import type { Store } from "./store";

export interface LeaseResult {
  held: boolean;
  staleByMs: number;
}

export const LEASE_TTL_MS = 15_000;

/**
 * Один писатель состояния: lease в meta. Второй процесс панели не начнёт
 * дублировать доставку, пока lease живого владельца не истечёт.
 */
export async function renewLeaseInStore(
  store: Store,
  workerId: string,
  nowMs: number,
  ttlMs: number = LEASE_TTL_MS,
): Promise<LeaseResult> {
  const raw = await store.metaGet("worker_lease");
  if (raw) {
    try {
      const parsed = JSON.parse(raw) as { id?: unknown; ts?: unknown };
      if (
        typeof parsed.id === "string" &&
        parsed.id !== workerId &&
        typeof parsed.ts === "number" &&
        nowMs - parsed.ts < ttlMs
      ) {
        return { held: false, staleByMs: ttlMs - (nowMs - parsed.ts) };
      }
    } catch {
      /* повреждённая запись lease — перезаписываем */
    }
  }
  await store.metaSet("worker_lease", JSON.stringify({ id: workerId, ts: nowMs }));
  return { held: true, staleByMs: 0 };
}
