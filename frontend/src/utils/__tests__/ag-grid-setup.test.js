import { beforeEach, describe, expect, it, vi } from "vitest";
import { resolveAgGridLicenseKey } from "src/config-global";

const setLicenseKeyMock = vi.fn();
const registerModulesMock = vi.fn();
const provideGlobalGridOptionsMock = vi.fn();

vi.mock("ag-grid-enterprise", () => ({
  CellSelectionModule: { moduleName: "CellSelectionModule" },
  ClipboardModule: { moduleName: "ClipboardModule" },
  LicenseManager: { setLicenseKey: setLicenseKeyMock },
  MasterDetailModule: { moduleName: "MasterDetailModule" },
  MenuModule: { moduleName: "MenuModule" },
  RichSelectModule: { moduleName: "RichSelectModule" },
  ServerSideRowModelApiModule: { moduleName: "ServerSideRowModelApiModule" },
  ServerSideRowModelModule: { moduleName: "ServerSideRowModelModule" },
  StatusBarModule: { moduleName: "StatusBarModule" },
}));

vi.mock("ag-grid-community", () => ({
  AllCommunityModule: { moduleName: "AllCommunityModule" },
  ModuleRegistry: { registerModules: registerModulesMock },
  provideGlobalGridOptions: provideGlobalGridOptionsMock,
}));

vi.mock("src/components/ag-grid/AgGridLoadingOverlay", () => ({
  default: () => null,
}));

describe("AG Grid license resolution", () => {
  beforeEach(() => {
    vi.resetModules();
    setLicenseKeyMock.mockReset();
    registerModulesMock.mockReset();
    provideGlobalGridOptionsMock.mockReset();
    delete window.__FUTURE_AGI_CONFIG__;
  });

  it("prefers runtime config over build-time env and trims whitespace", () => {
    expect(
      resolveAgGridLicenseKey(
        { VITE_AG_GRID_LICENSE_KEY: "  runtime-key-123  " },
        { VITE_AG_GRID_LICENSE_KEY: "build-key-456" },
      ),
    ).toBe("runtime-key-123");

    expect(
      resolveAgGridLicenseKey(
        {},
        { VITE_AG_GRID_LICENSE_KEY: "  build-key-456  " },
      ),
    ).toBe("build-key-456");

    expect(resolveAgGridLicenseKey({}, {})).toBe("");
  });

  it("calls LicenseManager.setLicenseKey when runtime key is configured", async () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_AG_GRID_LICENSE_KEY: "test-ag-grid-key",
    };

    await import("../ag-grid-setup");

    expect(setLicenseKeyMock).toHaveBeenCalledTimes(1);
    expect(setLicenseKeyMock).toHaveBeenCalledWith("test-ag-grid-key");
  });

  it("does not call LicenseManager.setLicenseKey when key is empty", async () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_AG_GRID_LICENSE_KEY: "",
    };

    await import("../ag-grid-setup");

    expect(setLicenseKeyMock).not.toHaveBeenCalled();
    // Without a key the server-side grids still need their modules.
    const registered = registerModulesMock.mock.calls[0][0].map(
      (m) => m.moduleName,
    );
    expect(registered).toContain("AllCommunityModule");
    expect(registered).toContain("ServerSideRowModelModule");
    expect(registered).toContain("ServerSideRowModelApiModule");
  });

  it("overrides AG Grid loadingError locale text so failed stub rows never display ERR", async () => {
    await import("../ag-grid-setup");

    expect(provideGlobalGridOptionsMock).toHaveBeenCalledWith(
      expect.objectContaining({
        localeText: expect.objectContaining({
          pageSizeSelectorLabel: "Rows per page:",
          loadingError: "Unable to load rows",
        }),
      }),
      "deep",
    );
  });
});
