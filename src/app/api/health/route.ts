import { isDbConfigured } from "@/db";
import { EXPECTED_TABLES } from "@/core/types";

export const dynamic = "force-dynamic";

/**
 * Health-check панели. Намеренно не бросает исключение и не требует БД:
 * ядро стенда умеет работать в памяти (фикс P0-5).
 */
export async function GET(): Promise<Response> {
  const base = {
    ok: true,
    service: "assistantd-panel",
    time: new Date().toISOString(),
    db_configured: isDbConfigured(),
    expected_tables: EXPECTED_TABLES.length,
  };
  try {
    const { getEngine } = await import("@/core/engine");
    const engine = await getEngine();
    const status = await engine.status();
    return Response.json({ ...base, engine: status });
  } catch (err) {
    return Response.json({
      ...base,
      ok: true,
      degraded: err instanceof Error ? err.message : String(err),
    });
  }
}
