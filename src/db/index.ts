import type { NodePgDatabase } from "drizzle-orm/node-postgres";

/**
 * Ленивое подключение к PostgreSQL (фикс замечания P0-5).
 *
 * Раньше `src/db/index.ts` бросал исключение на импорте, если DATABASE_URL
 * не задан, и панель не стартовала даже в режимах, где БД не нужна.
 * Теперь модуль импортируется безопасно, а пул создаётся только по требованию.
 */

export type DbHandle = NodePgDatabase<Record<string, never>>;

type Cached = {
  db: DbHandle;
  query: (text: string, params?: unknown[]) => Promise<unknown[]>;
  end: () => Promise<void>;
};

const globalForDb = globalThis as typeof globalThis & {
  __assistantdDb?: Cached | null;
  __assistantdDbPromise?: Promise<Cached | null>;
};

export function databaseUrl(): string | null {
  const url = process.env.DATABASE_URL;
  return url && url.trim() ? url.trim() : null;
}

export function isDbConfigured(): boolean {
  return databaseUrl() !== null;
}

/** null, если DATABASE_URL не задан — вызывающий обязан деградировать в память. */
export async function getDb(): Promise<Cached | null> {
  const url = databaseUrl();
  if (!url) return null;
  if (globalForDb.__assistantdDb) return globalForDb.__assistantdDb;
  if (globalForDb.__assistantdDbPromise) return globalForDb.__assistantdDbPromise;

  globalForDb.__assistantdDbPromise = (async (): Promise<Cached | null> => {
    const [{ Pool }, { drizzle }, schema] = await Promise.all([
      import("pg"),
      import("drizzle-orm/node-postgres"),
      import("./schema"),
    ]);
    const pool = new Pool({ connectionString: url, max: 5, connectionTimeoutMillis: 5000 });
    const db = drizzle(pool, { schema }) as unknown as DbHandle;
    const cached: Cached = {
      db,
      query: async (text, params = []) => {
        const res = await pool.query(text, params);
        return res.rows as unknown[];
      },
      end: async () => {
        await pool.end();
      },
    };
    globalForDb.__assistantdDb = cached;
    return cached;
  })().catch((err: unknown) => {
    globalForDb.__assistantdDbPromise = undefined;
    throw err;
  });

  return globalForDb.__assistantdDbPromise;
}

export async function resetDbCache(): Promise<void> {
  const cached = globalForDb.__assistantdDb;
  globalForDb.__assistantdDb = undefined;
  globalForDb.__assistantdDbPromise = undefined;
  if (cached) await cached.end().catch(() => undefined);
}
