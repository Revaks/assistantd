import { afterEach, beforeEach, vi } from "vitest";

/**
 * Тесты стенда не должны видеть окружение разработчика: ни PostgreSQL по DATABASE_URL,
 * ни живой демон по ASSISTANTD_SOCKET, ни токены из shell. На каждую переменную, которую
 * читает ядро, ставится пустое значение; после теста окружение возвращается как было.
 */
const VARIABLES = [
  "DATABASE_URL",
  "ASSISTANTD_SOCKET",
  "ASSISTANTD_RPC_URL",
  "ASSISTANTD_RPC_TOKEN",
  "ASSISTANTD_API_TOKEN",
  "ASSISTANTD_WEB_TOKEN",
  "ASSISTANTD_ALLOW_REMOTE_PANEL",
  "TELEGRAM_BOT_TOKEN",
];

beforeEach(() => {
  for (const name of VARIABLES) vi.stubEnv(name, "");
});

afterEach(() => {
  vi.unstubAllEnvs();
});
