import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../components/AlertsListView/AlertCells", () => ({
  IssueCell: () => null,
  LastTriggeredCell: () => null,
  StatusCell: () => null,
  TrendChartCell: () => null,
}));
vi.mock(
  "../../../common/EvalsTasks/Renderers/FilterChipsRenderer",
  () => ({ default: () => null }),
);
vi.mock(
  "../../../common/EvalsTasks/Renderers/EvalsAndTasksCustomToolTip",
  () => ({ default: () => null }),
);
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../../../../utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  endpoints: {},
}));

import {
  resetAlertSheetStoreState,
  useAlertSheetStore,
} from "../store/useAlertSheetStore";
import { useAlertStore } from "../store/useAlertStore";

const seedSelection = () => {
  useAlertSheetStore.setState({
    selectedRows: [{ id: "a-1" }, { id: "a-2" }],
    selectedAll: true,
    excludingIds: new Set(["a-3"]),
    alertRuleDetails: { id: "monitor-a", name: "Alert A" },
    searchQuery: "timeout",
  });
};

describe("alert sheet issue selection reset on drawer transitions", () => {
  beforeEach(() => {
    resetAlertSheetStoreState();
    useAlertStore.setState({ openSheetView: "monitor-a" });
  });

  it("clears selectedRows, selectedAll, and excludingIds on handleCloseSheetView", () => {
    seedSelection();

    useAlertStore.getState().handleCloseSheetView();

    const sheet = useAlertSheetStore.getState();
    expect(useAlertStore.getState().openSheetView).toBeNull();
    expect(sheet.selectedRows).toEqual([]);
    expect(sheet.selectedAll).toBe(false);
    expect(sheet.excludingIds).toBeInstanceOf(Set);
    expect(sheet.excludingIds.size).toBe(0);
  });

  it("clears stale selection when opening another alert via handleOpenSheetView", () => {
    seedSelection();

    useAlertStore.getState().handleOpenSheetView("monitor-b");

    const sheet = useAlertSheetStore.getState();
    expect(useAlertStore.getState().openSheetView).toBe("monitor-b");
    expect(sheet.selectedRows).toEqual([]);
    expect(sheet.selectedAll).toBe(false);
    expect(sheet.excludingIds).toBeInstanceOf(Set);
    expect(sheet.excludingIds.size).toBe(0);
  });

  it("resetSelection clears selection fields without wiping non-selection sheet state", () => {
    seedSelection();

    useAlertSheetStore.getState().resetSelection();

    const sheet = useAlertSheetStore.getState();
    expect(sheet.selectedRows).toEqual([]);
    expect(sheet.selectedAll).toBe(false);
    expect(sheet.excludingIds.size).toBe(0);
    expect(sheet.alertRuleDetails).toEqual({ id: "monitor-a", name: "Alert A" });
    expect(sheet.searchQuery).toBe("timeout");
  });
});
