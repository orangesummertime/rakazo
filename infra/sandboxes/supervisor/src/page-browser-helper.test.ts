import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { expect, it } from "vitest";

it("checks live page browser protocol failure handling offline", { timeout: 130_000 }, () => {
  const tests = fileURLToPath(new URL("../../computer/test_page_browser.py", import.meta.url));
  // The complete protocol suite includes real socket/deadline checks and can
  // exceed a minute even without CPU contention. Keep every check enabled.
  expect(() => execFileSync("python3", [tests], { timeout: 120_000, stdio: "pipe" })).not.toThrow();
});
