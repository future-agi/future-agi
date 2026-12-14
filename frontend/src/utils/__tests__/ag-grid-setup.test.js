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
  });

  it("registers ServerSideRowModelModule even without a licence key so self-hosted Data grids render", async () => {
    vi.doMock("src/config-global", () => ({ AG_GRID_LICENSE_KEY: "" }));

    await import("../ag-grid-setup");

    expect(setLicenseKeyMock).not.toHaveBeenCalled();
    const registered = registerModulesMock.mock.calls[0][0].map(
      (m) => m.moduleName,
    );
    expect(registered).toContain("AllCommunityModule");
    expect(registered).toContain("ServerSideRowModelModule");
    expect(registered).toContain("ServerSideRowModelApiModule");
  });

  it("sets the licence key when configured", async () => {
    vi.doMock("src/config-global", () => ({
      AG_GRID_LICENSE_KEY: "test-ag-grid-license-key",
    }));

    await import("../ag-grid-setup");

    expect(setLicenseKeyMock).toHaveBeenCalledWith("test-ag-grid-license-key");
    const registered = registerModulesMock.mock.calls[0][0].map(
      (m) => m.moduleName,
    );
    expect(registered).toContain("ServerSideRowModelModule");
  });
});
