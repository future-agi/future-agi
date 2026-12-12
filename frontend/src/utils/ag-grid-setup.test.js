import { describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  provideGlobalGridOptions: vi.fn(),
  registerModules: vi.fn(),
  setLicenseKey: vi.fn(),
}));

vi.mock("ag-grid-community", () => ({
  AllCommunityModule: {},
  ModuleRegistry: { registerModules: mocks.registerModules },
  provideGlobalGridOptions: mocks.provideGlobalGridOptions,
}));

vi.mock("ag-grid-enterprise", () => ({
  CellSelectionModule: {},
  LicenseManager: { setLicenseKey: mocks.setLicenseKey },
  ClipboardModule: {},
  MasterDetailModule: {},
  MenuModule: {},
  RichSelectModule: {},
  ServerSideRowModelApiModule: {},
  ServerSideRowModelModule: {},
  StatusBarModule: {},
}));

vi.mock("src/components/ag-grid/AgGridLoadingOverlay", () => ({
  default: () => null,
}));

describe("AG Grid shared set-up", () => {
  it("registers a readable label for failed row cells", async () => {
    vi.resetModules();
    mocks.provideGlobalGridOptions.mockClear();

    await import("./ag-grid-setup");

    expect(mocks.provideGlobalGridOptions).toHaveBeenCalledTimes(1);
    const [options] = mocks.provideGlobalGridOptions.mock.calls[0];
    expect(options.localeText.loadingError).toBe("Unable to load row");
    expect(options.localeText.pageSizeSelectorLabel).toBe("Rows per page:");
  });
});
