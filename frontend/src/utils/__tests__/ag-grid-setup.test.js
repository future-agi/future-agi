import { beforeEach, describe, expect, it, vi } from "vitest";

const registerModulesMock = vi.fn();
const provideGlobalGridOptionsMock = vi.fn();
const setLicenseKeyMock = vi.fn();

vi.mock("ag-grid-community", () => ({
  AllCommunityModule: { moduleName: "AllCommunityModule" },
  ModuleRegistry: { registerModules: registerModulesMock },
  provideGlobalGridOptions: provideGlobalGridOptionsMock,
}));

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

vi.mock("src/components/ag-grid/AgGridLoadingOverlay", () => ({
  default: () => null,
}));

describe("ag-grid-setup", () => {
  beforeEach(() => {
    vi.resetModules();
    setLicenseKeyMock.mockReset();
    registerModulesMock.mockReset();
    provideGlobalGridOptionsMock.mockReset();
    if (typeof window !== "undefined") {
      delete window.__FUTURE_AGI_CONFIG__;
      delete window._env_;
    }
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

  it("registers only Community modules when __FUTURE_AGI_CONFIG__.VITE_AG_GRID_COMMUNITY_ONLY=true and no key is set", async () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_AG_GRID_LICENSE_KEY: "",
      VITE_AG_GRID_COMMUNITY_ONLY: "true",
    };
    vi.doMock("src/config-global", () => ({ AG_GRID_LICENSE_KEY: "" }));

    await import("../ag-grid-setup");

    expect(setLicenseKeyMock).not.toHaveBeenCalled();
    const registered = registerModulesMock.mock.calls[0][0].map(
      (m) => m.moduleName,
    );
    expect(registered).toEqual(["AllCommunityModule"]);
  });
});
