import { readFileSync, readdirSync, statSync } from "node:fs";
import { join, relative, resolve } from "node:path";
import { cwd } from "node:process";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AG_GRID_MODE_OVERRIDE } from "src/utils/ag-grid-license";

const { registered, licenseKeys, gridOptions } = vi.hoisted(() => ({
  registered: [],
  licenseKeys: [],
  gridOptions: [],
}));

vi.mock("ag-grid-community", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ModuleRegistry: {
      ...actual.ModuleRegistry,
      registerModules: (modules) => registered.push(modules),
    },
    provideGlobalGridOptions: (...args) => gridOptions.push(args),
  };
});
vi.mock("ag-grid-enterprise", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    LicenseManager: { setLicenseKey: (key) => licenseKeys.push(key) },
  };
});
vi.mock("src/components/ag-grid/AgGridLoadingOverlay", () => ({
  default: () => null,
}));

const moduleNames = (modules) => modules.map((m) => m.moduleName).sort();
// The key is read once, when config-global loads, so each case loads the
// modules again after setting config.js and the build env.
const loadLicense = () => import("src/utils/ag-grid-license");

describe("AG Grid licence mode", () => {
  let savedMode;
  let savedConfig;

  beforeEach(() => {
    savedMode = globalThis[AG_GRID_MODE_OVERRIDE];
    savedConfig = window.__FUTURE_AGI_CONFIG__;
    delete globalThis[AG_GRID_MODE_OVERRIDE];
    window.__FUTURE_AGI_CONFIG__ = {};
    registered.length = 0;
    licenseKeys.length = 0;
    gridOptions.length = 0;
    vi.resetModules();
  });

  afterEach(() => {
    globalThis[AG_GRID_MODE_OVERRIDE] = savedMode;
    window.__FUTURE_AGI_CONFIG__ = savedConfig;
    vi.unstubAllEnvs();
  });

  it("reads the key from config.js first, then the build", async () => {
    vi.stubEnv("VITE_AG_GRID_LICENSE_KEY", "");
    expect((await loadLicense()).getAgGridLicenseKey()).toBe("");

    vi.resetModules();
    vi.stubEnv("VITE_AG_GRID_LICENSE_KEY", " build-key ");
    expect((await loadLicense()).getAgGridLicenseKey()).toBe("build-key");

    vi.resetModules();
    window.__FUTURE_AGI_CONFIG__ = { VITE_AG_GRID_LICENSE_KEY: "runtime-key" };
    expect((await loadLicense()).getAgGridLicenseKey()).toBe("runtime-key");
  });

  it("is Community without a key", async () => {
    vi.stubEnv("VITE_AG_GRID_LICENSE_KEY", "");
    expect((await loadLicense()).isAgGridEnterpriseEnabled()).toBe(false);

    vi.resetModules();
    window.__FUTURE_AGI_CONFIG__ = { VITE_AG_GRID_LICENSE_KEY: "   " };
    expect((await loadLicense()).isAgGridEnterpriseEnabled()).toBe(false);

    vi.resetModules();
    window.__FUTURE_AGI_CONFIG__ = { VITE_AG_GRID_LICENSE_KEY: "k" };
    expect((await loadLicense()).isAgGridEnterpriseEnabled()).toBe(true);
  });

  // Without a key the server-side grids (traces, spans, sessions, users,
  // annotations, Error Feed, alerts, knowledge bases, datasets) still render:
  // src/components/ag-grid/AgGridReact.jsx runs them on the Community infinite
  // row model (AgGridReact.community.test.jsx), and the inventory below fails if
  // a grid bypasses that wrapper.
  it("registers AG Grid Community only, and no licence, without a key", async () => {
    vi.stubEnv("VITE_AG_GRID_LICENSE_KEY", "");
    const setup = await import("src/utils/ag-grid-setup");
    expect(setup.AG_GRID_ENTERPRISE).toBe(false);
    expect(registered).toHaveLength(1);
    expect(moduleNames(registered[0])).toEqual(["AllCommunity"]);
    expect(licenseKeys).toEqual([]);
  });

  it("registers the Enterprise modules and the key when one is configured", async () => {
    vi.stubEnv("VITE_AG_GRID_LICENSE_KEY", "");
    window.__FUTURE_AGI_CONFIG__ = { VITE_AG_GRID_LICENSE_KEY: "runtime-key" };
    const setup = await import("src/utils/ag-grid-setup");
    expect(setup.AG_GRID_ENTERPRISE).toBe(true);
    expect(moduleNames(registered[0])).toEqual(
      [
        "AllCommunity",
        "CellSelection",
        "Clipboard",
        "MasterDetail",
        "Menu",
        "RichSelect",
        "RowGrouping",
        "ServerSideRowModel",
        "ServerSideRowModelApi",
        "StatusBar",
      ].sort(),
    );
    expect(licenseKeys).toEqual(["runtime-key"]);
  });

  it("overrides AG Grid loadingError locale text so failed stub rows never display ERR", async () => {
    vi.stubEnv("VITE_AG_GRID_LICENSE_KEY", "");
    await import("src/utils/ag-grid-setup");
    expect(gridOptions).toContainEqual([
      expect.objectContaining({
        localeText: expect.objectContaining({
          pageSizeSelectorLabel: "Rows per page:",
          loadingError: "Unable to load rows",
        }),
      }),
      "deep",
    ]);
  });

  it("is passed to the UI container at start", () => {
    const entrypoint = readFileSync(
      resolve(cwd(), "docker-entrypoint.sh"),
      "utf8",
    );
    expect(entrypoint).toMatch(/^VITE_AG_GRID_LICENSE_KEY$/m);
  });
});

// Every grid goes through src/components/ag-grid/AgGridReact.jsx, which is
// what keeps a keyless grid on AG Grid Community.
describe("AG Grid inventory", () => {
  const SRC = resolve(cwd(), "src");
  const COMPAT = "components/ag-grid/AgGridReact.jsx";
  const isTest = (path) => /__tests__|\.test\.|\.spec\./.test(path);
  const sources = [];
  const walk = (dir) => {
    for (const name of readdirSync(dir)) {
      const path = join(dir, name);
      if (statSync(path).isDirectory()) walk(path);
      else if (/\.(jsx?|tsx?)$/.test(name) && !isTest(path)) sources.push(path);
    }
  };
  walk(SRC);

  it("imports AgGridReact only through the app's wrapper", () => {
    const direct = sources
      .filter((path) => relative(SRC, path) !== COMPAT)
      .filter((path) =>
        /from\s+["']ag-grid-react["']/.test(readFileSync(path, "utf8")),
      )
      .map((path) => relative(SRC, path));
    expect(direct).toEqual([]);
  });

  it("imports AG Grid Enterprise only in the set-up", () => {
    const direct = sources
      .filter((path) =>
        /from\s+["']ag-grid-enterprise["']/.test(readFileSync(path, "utf8")),
      )
      .map((path) => relative(SRC, path));
    expect(direct).toEqual(["utils/ag-grid-setup.js"]);
  });

  it("calls only server-side grid APIs the Community adapter provides", () => {
    const handled = new Set([
      "applyServerSideTransaction",
      "applyServerSideTransactionAsync",
      "flushServerSideAsyncTransactions",
      "getServerSideGroupLevelState",
      "getServerSideSelectionState",
      "refreshServerSide",
      "retryServerSideLoads",
      "setServerSideDatasource",
      "setServerSideSelectionState",
      // AG Grid allows these on the client-side and server-side row models
      // only, so a converted grid needs the adapter's own.
      "collapseAll",
      "expandAll",
      "onRowHeightChanged",
    ]);
    const used = new Set();
    for (const path of sources) {
      const text = readFileSync(path, "utf8");
      for (const match of text.matchAll(
        /\.([a-zA-Z]*ServerSide[a-zA-Z]*|expandAll|collapseAll|onRowHeightChanged)\s*\??\.?\(/g,
      )) {
        used.add(match[1]);
      }
    }
    expect([...used].filter((name) => !handled.has(name))).toEqual([]);
  });
});
