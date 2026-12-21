import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it, expect } from "vitest";
import { isOmegaConsoleEnabled } from "../flags";

const currentDir = path.dirname(fileURLToPath(import.meta.url));

describe("VITE_OMEGA_CONSOLE flag and nav/route parity (no orphan omega modules)", () => {
  it("defaults disabled when unset and enables only for explicit truthy values", () => {
    expect(isOmegaConsoleEnabled({})).toBe(false);
    expect(isOmegaConsoleEnabled({ VITE_OMEGA_CONSOLE: "" })).toBe(false);
    expect(isOmegaConsoleEnabled({ VITE_OMEGA_CONSOLE: "0" })).toBe(false);
    expect(isOmegaConsoleEnabled({ VITE_OMEGA_CONSOLE: "false" })).toBe(false);
    expect(isOmegaConsoleEnabled({ VITE_OMEGA_CONSOLE: "1" })).toBe(true);
    expect(isOmegaConsoleEnabled({ VITE_OMEGA_CONSOLE: "true" })).toBe(true);
  });

  it("keeps sidebar navigation and dashboard route registration free of unmatched Omega Console entries", () => {
    const navSrc = fs.readFileSync(
      path.resolve(
        currentDir,
        "../../../../layouts/dashboard/config-navigation.jsx",
      ),
      "utf8",
    );
    const routesSrc = fs.readFileSync(
      path.resolve(currentDir, "../../../../routes/sections/dashboard.jsx"),
      "utf8",
    );
    const navHasOmega = /\/dashboard\/(?:omega|studio|console)\b/.test(navSrc);
    const routesHaveOmega = /path:\s*["'](?:omega|studio|console)["']/.test(
      routesSrc,
    );
    expect(navHasOmega).toBe(routesHaveOmega);
  });
});
