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
    vi.doUnmock("src/config-global");
    delete window.__FUTURE_AGI_CONFIG__;
    delete window._env_;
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

  it("registers ServerSideRowModelModule by default so serverSide grids avoid error #200", async () => {
    vi.doMock("src/config-global", () => ({ AG_GRID_LICENSE_KEY: "" }));
    await import("../ag-grid-setup");
    expect(registerModulesMock).toHaveBeenCalledTimes(1);
    const modules = registerModulesMock.mock.calls[0][0];
    expect(modules.some((m) => m.moduleName === "ServerSideRowModelModule")).toBe(
      true,
    );
    expect(setLicenseKeyMock).not.toHaveBeenCalled();
  });

  it("registers only Community modules when VITE_AG_GRID_COMMUNITY_ONLY=true and no key is set", async () => {
    window._env_ = { VITE_AG_GRID_COMMUNITY_ONLY: "true" };
    vi.doMock("src/config-global", () => ({ AG_GRID_LICENSE_KEY: "" }));
    await import("../ag-grid-setup");
    expect(registerModulesMock).toHaveBeenCalledTimes(1);
    const modules = registerModulesMock.mock.calls[0][0];
    expect(modules).toEqual([{ moduleName: "AllCommunityModule" }]);
    expect(setLicenseKeyMock).not.toHaveBeenCalled();
  });

  it("registers Enterprise modules and sets the license key when configured", async () => {
    vi.doMock("src/config-global", () => ({
      AG_GRID_LICENSE_KEY: "test-ag-grid-license-key",
    }));
    await import("../ag-grid-setup");
    expect(registerModulesMock).toHaveBeenCalledTimes(1);
    const modules = registerModulesMock.mock.calls[0][0];
    expect(modules.some((m) => m.moduleName === "ServerSideRowModelModule")).toBe(
      true,
    );
    expect(setLicenseKeyMock).toHaveBeenCalledWith("test-ag-grid-license-key");
  });
});
