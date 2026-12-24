import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { render } from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  openSheetView: "alert-A",
  mainPage: true,
  lastDataSource: null,
  axiosGet: vi.fn(),
  handleProjectChange: vi.fn(),
  handleChangeAlertType: vi.fn(),
  handleStartCreatingAlerts: vi.fn(),
  setCurrentTab: vi.fn(),
  setOpenCreateAlerts: vi.fn(),
  sheet: {
    handleViewTrace: vi.fn(),
    alertRuleDetails: null,
    refreshGrid: vi.fn(),
    setAlertRuleDetails: vi.fn(),
    setSelectedRows: vi.fn(),
    selectedRows: [],
    setTotalRows: vi.fn(),
    setColumns: vi.fn(),
    columns: [],
    gridRef: { current: null },
  },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.axiosGet },
  endpoints: {
    project: {
      getAlertDetails: (id) => `/tracer/user-alerts/${id}/details/`,
      getAlertGraph: (id) => `/tracer/user-alerts/${id}/graph/`,
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/selection-bar", () => ({ default: () => null }));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));
vi.mock("src/components/ColumnDropdown/ColumnDropdown", () => ({
  default: () => null,
}));
vi.mock("src/components/filter", () => ({
  ObjectFilterPanel: () => null,
}));
vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: ({ serverSideDatasource }) => {
    mocks.lastDataSource = serverSideDatasource;
    return null;
  },
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/sections/projects/LLMTracing/TracingControls", () => ({
  default: () => null,
}));
vi.mock("../components/AlertsChart", () => ({ default: () => null }));
vi.mock("../components/DuplicateALert", () => ({ default: () => null }));
vi.mock("../components/AlertsSheetView/AlertDetails", () => ({
  default: () => null,
}));
vi.mock("../useMuteAlerMutation", () => ({
  useMuteAlertsMutation: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../store/useAlertStore", () => ({
  useAlertStore: () => ({
    openCreateAlerts: false,
    openSheetView: mocks.openSheetView,
    handleCloseSheetView: vi.fn(),
    handleProjectChange: mocks.handleProjectChange,
    handleStartCreatingAlerts: mocks.handleStartCreatingAlerts,
    handleChangeAlertType: mocks.handleChangeAlertType,
    setCurrentTab: mocks.setCurrentTab,
    setOpenCreateAlerts: mocks.setOpenCreateAlerts,
    mainPage: mocks.mainPage,
    refreshGrid: vi.fn(),
  }),
}));
vi.mock("../store/useAlertSheetView", () => ({
  useAlertSheetView: () => mocks.sheet,
}));
vi.mock("../store/useAlertSheetFilterStore", () => ({
  useAlertSheetFilterShallow: () => ({
    filters: [],
    setFilters: vi.fn(),
    clearFilters: vi.fn(),
  }),
}));

import Issues from "../components/AlertsSheetView/Issues";
import AlertsSheetView from "../components/AlertsSheetView/AlertsSheetView";

const createDeferred = () => {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
};

const makeDetailsResponse = (id, name, project) => ({
  data: {
    result: {
      id,
      name,
      project,
      logs: { results: [], metadata: { total_rows: 0 } },
    },
  },
});

const makeGridParams = () => ({
  request: { startRow: 0, endRow: 20, sortModel: [] },
  success: vi.fn(),
  fail: vi.fn(),
  api: { forEachNode: vi.fn() },
});

describe("Observe Alerts stale details response handling", () => {
  beforeEach(() => {
    mocks.openSheetView = "alert-A";
    mocks.mainPage = true;
    mocks.lastDataSource = null;
    mocks.axiosGet.mockReset();
    mocks.handleProjectChange.mockReset();
    mocks.handleChangeAlertType.mockReset();
    mocks.handleStartCreatingAlerts.mockReset();
    mocks.setCurrentTab.mockReset();
    mocks.setOpenCreateAlerts.mockReset();
    mocks.sheet.alertRuleDetails = null;
    mocks.sheet.setAlertRuleDetails.mockReset();
    mocks.sheet.setTotalRows.mockReset();
    mocks.sheet.setColumns.mockReset();
  });

  it("drops a slow details response for alert A after switching to alert B", async () => {
    const deferredA = createDeferred();
    const deferredB = createDeferred();
    mocks.axiosGet.mockImplementation((url) => {
      if (url.includes("alert-A")) return deferredA.promise;
      if (url.includes("alert-B")) return deferredB.promise;
      return new Promise(() => {});
    });

    const { rerender } = render(<Issues />);
    const paramsA = makeGridParams();
    const reqA = mocks.lastDataSource.getRows(paramsA);

    mocks.openSheetView = "alert-B";
    rerender(<Issues />);
    const paramsB = makeGridParams();
    const reqB = mocks.lastDataSource.getRows(paramsB);

    await act(async () => {
      deferredB.resolve(makeDetailsResponse("alert-B", "B-cost", "project-2"));
      await reqB;
    });

    expect(mocks.sheet.setAlertRuleDetails).toHaveBeenCalledTimes(1);
    expect(mocks.sheet.setAlertRuleDetails).toHaveBeenLastCalledWith(
      expect.objectContaining({ id: "alert-B", name: "B-cost" }),
    );
    expect(mocks.handleProjectChange).toHaveBeenCalledWith("project-2");

    await act(async () => {
      deferredA.resolve(
        makeDetailsResponse("alert-A", "A-latency", "project-1"),
      );
      await reqA;
    });

    expect(mocks.sheet.setAlertRuleDetails).toHaveBeenCalledTimes(1);
    expect(mocks.handleProjectChange).toHaveBeenCalledTimes(1);
    expect(paramsA.success).not.toHaveBeenCalled();
  });

  it("drops a slow details response after the drawer closes", async () => {
    const deferredA = createDeferred();
    mocks.axiosGet.mockReturnValue(deferredA.promise);

    const { rerender } = render(<Issues />);
    const paramsA = makeGridParams();
    const reqA = mocks.lastDataSource.getRows(paramsA);

    mocks.openSheetView = null;
    rerender(<Issues />);

    await act(async () => {
      deferredA.resolve(
        makeDetailsResponse("alert-A", "A-latency", "project-1"),
      );
      await reqA;
    });

    expect(mocks.sheet.setAlertRuleDetails).not.toHaveBeenCalled();
    expect(mocks.handleProjectChange).not.toHaveBeenCalled();
    expect(paramsA.success).not.toHaveBeenCalled();
  });

  it("disables Edit Rule until alertRuleDetails matches the open alert id", () => {
    mocks.axiosGet.mockReturnValue(new Promise(() => {}));
    mocks.openSheetView = "alert-B";
    mocks.sheet.alertRuleDetails = {
      id: "alert-A",
      name: "A-latency",
      project: "project-1",
      metricType: "span_response_time",
    };

    const { rerender } = render(
      <QueryClientProvider client={new QueryClient()}>
        <AlertsSheetView />
      </QueryClientProvider>,
    );

    const editButton = document.querySelector(
      '[data-alert-sheet-action="edit"]',
    );
    const muteButton = document.querySelector(
      '[data-alert-sheet-action="mute"], [data-alert-sheet-action="unmute"]',
    );
    expect(editButton).toBeDisabled();
    expect(muteButton).toBeDisabled();
    expect(document.body.textContent).not.toContain("A-latency");
    fireEvent.click(editButton);
    expect(mocks.handleProjectChange).not.toHaveBeenCalled();
    expect(mocks.setOpenCreateAlerts).not.toHaveBeenCalled();

    mocks.sheet.alertRuleDetails = {
      id: "alert-B",
      name: "B-cost",
      project: "project-2",
      metricType: "cost",
    };
    rerender(
      <QueryClientProvider client={new QueryClient()}>
        <AlertsSheetView />
      </QueryClientProvider>,
    );

    expect(editButton).not.toBeDisabled();
    expect(muteButton).not.toBeDisabled();
    expect(document.body.textContent).toContain("B-cost");
    fireEvent.click(editButton);
    expect(mocks.handleProjectChange).toHaveBeenCalledWith("project-2");
    expect(mocks.handleChangeAlertType).toHaveBeenCalledWith("cost");
    expect(mocks.setOpenCreateAlerts).toHaveBeenCalledWith(true);
  });

  it("allows concurrent AG-Grid page blocks for the same open alert without cancelling each other", async () => {
    const deferredPage0 = createDeferred();
    const deferredPage1 = createDeferred();
    const signals = [];
    mocks.axiosGet.mockImplementation((_url, config) => {
      signals.push(config.signal);
      if (config.params.page_number === 0) return deferredPage0.promise;
      return deferredPage1.promise;
    });

    render(<Issues />);
    const params0 = {
      ...makeGridParams(),
      request: { startRow: 0, endRow: 10, sortModel: [] },
    };
    const params1 = {
      ...makeGridParams(),
      request: { startRow: 10, endRow: 20, sortModel: [] },
    };

    const req0 = mocks.lastDataSource.getRows(params0);
    const req1 = mocks.lastDataSource.getRows(params1);

    expect(signals).toHaveLength(2);
    expect(signals[0].aborted).toBe(false);
    expect(signals[1].aborted).toBe(false);

    await act(async () => {
      deferredPage0.resolve(
        makeDetailsResponse("alert-A", "A-latency", "project-1"),
      );
      deferredPage1.resolve(
        makeDetailsResponse("alert-A", "A-latency", "project-1"),
      );
      await Promise.all([req0, req1]);
    });

    expect(params0.success).toHaveBeenCalledTimes(1);
    expect(params1.success).toHaveBeenCalledTimes(1);
    expect(params0.fail).not.toHaveBeenCalled();
    expect(params1.fail).not.toHaveBeenCalled();
  });
});
