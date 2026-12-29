import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// With VITE_OMEGA_CONSOLE unset (the Compose default), the Omega products follow
// GET /omega/api/healthz (flags.js). Nothing asks the gateway unless the app
// boot does, and the switch then stays off on every self-hosted install.
describe("Omega switch at app boot", () => {
  it("asks the Omega gateway once before the first render", () => {
    const main = readFileSync("src/main.jsx", "utf8");
    expect(main).toContain(
      'import { settleOmegaConsoleSwitch } from "./sections/omega/shell/flags";',
    );
    const call = main.indexOf("\nsettleOmegaConsoleSwitch();");
    expect(call).toBeGreaterThan(-1);
    expect(call).toBeLessThan(main.indexOf("\nroot.render("));
  });
});
