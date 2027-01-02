import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it, vi } from "vitest";

vi.mock("vite", () => ({ defineConfig: (config) => config }));
vi.mock("@vitejs/plugin-react-swc", () => ({
  default: () => ({ name: "vite:react-swc" }),
}));
vi.mock("vite-plugin-checker", () => ({
  default: () => ({ name: "vite-plugin-checker" }),
}));

const frontendRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../../..",
);
const read = (rel) => fs.readFileSync(path.join(frontendRoot, rel), "utf8");

describe("auth initial load bundle isolation", () => {
  it("keeps heavy dashboard and editor imports out of main.jsx and app.jsx", () => {
    const mainSrc = read("src/main.jsx");
    const appSrc = read("src/app.jsx");
    const dashboardRoutesSrc = read("src/routes/sections/dashboard.jsx");
    const omegaRoutesSrc = read("src/routes/sections/omega.jsx");
    const registerPageSrc = read("src/pages/auth/jwt/register.jsx");
    const loginPageSrc = read("src/pages/auth/jwt/login.jsx");

    expect(mainSrc).not.toMatch(/import\s+["']\.\/utils\/apexchartsCompat["']/);
    expect(mainSrc).not.toMatch(/import\s+["']quill\/dist\/quill\.snow\.css["']/);

    expect(appSrc).not.toMatch(
      /import\s+\{\s*LocalizationProvider\s*\}\s+from\s+["']\.\/locales["']/,
    );
    expect(appSrc).not.toMatch(
      /import\s+\{\s*ReactQueryDevtools\s*\}\s+from\s+["']@tanstack\/react-query-devtools["']/,
    );
    expect(appSrc).not.toMatch(
      /import\s+UploadLimitNotification\s+from/,
    );
    expect(appSrc).toContain("prefetchQuery(deploymentInfoQueryOptions())");

    expect(dashboardRoutesSrc).not.toMatch(
      /^import\s+DashboardLayout\s+from\s+["']src\/layouts\/dashboard["']/m,
    );
    expect(omegaRoutesSrc).not.toMatch(
      /^import\s+ConsoleFramePage\s+from/m,
    );
    expect(omegaRoutesSrc).not.toMatch(
      /^import\s+OmegaConsoleLayout\s+from/m,
    );

    // Direct imports prevent register from pulling login (and vice versa).
    expect(registerPageSrc).not.toMatch(/from\s+["']src\/sections\/auth\/jwt["']/);
    expect(loginPageSrc).not.toMatch(/from\s+["']src\/sections\/auth\/jwt["']/);
  });

  it("preloads core shell chunks while excluding heavy lazy feature chunks", async () => {
    const { default: config } = await import("../../../vite.config.js");
    const preload = config.build?.modulePreload;
    expect(preload).toBeTruthy();
    expect(typeof preload.resolveDependencies).toBe("function");

    const filtered = preload.resolveDependencies("index.html", [
      "assets/vendor-abc.js",
      "assets/mui-abc.js",
      "assets/main-abc.js",
      "assets/grid-abc.js",
      "assets/openapi-contract.generated-abc.js",
      "assets/sentry-replay-abc.js",
      "assets/DashboardLayout-abc.js",
      "assets/CommandPalette-abc.js",
      "assets/apexcharts-abc.js",
      "assets/pdfjs-abc.js",
    ]);

    expect(filtered).toEqual([
      "assets/vendor-abc.js",
      "assets/mui-abc.js",
      "assets/main-abc.js",
    ]);
  });
});
