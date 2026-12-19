import { defineConfig } from "drizzle-kit";
import { config as loadEnv } from "dotenv";

/**
 * Фикс замечания P1-7: креды больше не захардкожены в репозитории —
 * drizzle-kit читает DATABASE_URL из окружения (.env локально, секреты CI — из CI).
 */
loadEnv({ path: ".env" });

const url = process.env.DATABASE_URL;
if (!url) {
  throw new Error(
    "DATABASE_URL не задан: скопируйте .env.example в .env (панель без БД работает на встроенном ядре, drizzle-kit — нет)",
  );
}

export default defineConfig({
  dialect: "postgresql",
  schema: "./src/db/schema.ts",
  out: "./drizzle",
  dbCredentials: { url },
});
