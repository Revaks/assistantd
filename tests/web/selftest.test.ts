import { describe, expect, it } from "vitest";
import { SELFTEST_CASES, runSelftests } from "@/core/selftest";

describe("the built-in selftest as runnable tests", () => {
  it("declares 22 cases", () => {
    expect(SELFTEST_CASES).toHaveLength(22);
  });

  for (const def of SELFTEST_CASES) {
    it(`${def.group}: ${def.name}`, async () => {
      await def.run(); // утверждение бросает исключение — тест падает с его сообщением
    });
  }

  it("runSelftests (the panel's system.selftest) reports every case as passed", async () => {
    const result = await runSelftests();
    expect(result.total).toBe(22);
    expect(result.failed).toBe(0);
    expect(result.passed).toBe(22);
    expect(result.cases.map((c) => c.ok)).toEqual(Array(22).fill(true));
  });
});
