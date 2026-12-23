import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

export default defineConfig({
  resolve: {
    // тот же алиас, что и в tsconfig.json ("@/*" -> "./src/*")
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  test: {
    environment: "node",
    include: ["tests/web/**/*.test.ts"],
    setupFiles: ["tests/web/setup.ts"],
  },
});
