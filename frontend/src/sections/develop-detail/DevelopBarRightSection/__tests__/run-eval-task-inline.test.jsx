// The dataset toolbar does not offer `Run eval task` (or mount
// DatasetEvalTaskBridge) while dataset-source eval scoring is not wired;
// `Add rows` stays the toolbar's pinned primary button.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { QueryClient } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const { h, Null } = vi.hoisted(() => ({
  h: { actions: null },
  Null: () => null,
}));

vi.mock("src/sections/common/ux/oneview/ActionBar", () => ({
  default: ({ actions }) => {
    h.actions = actions;
    return null;
  },
}));
vi.mock("src/sections/common/ux/oneview/ViewMenu", () => ({ default: Null }));
vi.mock("../../DataTab/DataGrid/useDataToolbarView", () => ({
  default: () => ({
    gridView: { density: "comfortable", setDensity: () => {} },
    viewState: null,
    applyView: () => {},
    modified: false,
    resetView: () => {},
  }),
}));
vi.mock("../../DataTab/DataGrid/useDataGridLayout", () => ({
  default: () => ({ isDefault: true, hiddenCount: 0, openMenu: () => {} }),
  DATA_GRID_SURFACE: "data-grid",
}));
vi.mock("../../DataTab/DataGrid/FloatingSelectionBar", () => ({
  default: Null,
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: () => {} }),
}));
vi.mock("../../DataTab/DatapointDrawerV2/useRowViewUrl", () => ({
  default: () => ({ openRow: () => {} }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: () => {} }));
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: Null,
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { edit: true, download: true, run: true },
    reason: () => "",
  }),
}));
vi.mock("src/sections/develop/AddRowDrawer/AddRowDrawer", () => ({
  default: Null,
}));
vi.mock("../../AddColumn/AddColumnDrawer", () => ({ default: Null }));
vi.mock("../DevelopDataSelectionActive", () => ({ default: Null }));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: () => {},
}));
vi.mock(
  "src/sections/develop/AddRowDrawer/EditSyntheticData/SyntheticSummaryDrawer",
  () => ({ default: Null }),
);
vi.mock("src/sections/develop/AddRowDrawer/EditSyntheticData/state", () => ({
  useEditSyntheticDataStore: () => ({ setOpenSummaryDrawer: () => {} }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("src/components/iconify", () => ({ default: Null }));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "task_suite", dataset: null }),
}));
vi.mock("src/sections/common/Values/SchemaDrawer", () => ({
  default: Null,
}));
vi.mock("../../DataTab/DatasetEvalTaskBridge", () => ({
  default: () => <div data-testid="eval-task-bridge" />,
}));

import DevelopDataRightSection from "../DevelopDataRightSection";
import { insertAfterRunPrompt } from "../../DataTab/datasetEvalTaskAction";
import { fitActions } from "src/sections/common/ux/oneview/fitActions";

const renderToolbar = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // test-utils adds the app theme and a BrowserRouter at the current URL.
  window.history.pushState({}, "", "/develop/ds-1");
  render(
    <Routes>
      <Route
        path="/develop/:dataset"
        element={<DevelopDataRightSection {...props} />}
      />
    </Routes>,
    { queryClient: client },
  );
};
const ids = () => (h.actions ?? []).map((a) => a.id);

beforeEach(() => {
  setLaunchOverrideForTest({ launch: false });
  h.actions = null;
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("dataset toolbar eval task absence", () => {
  it("does not include a Run eval task action or mount DatasetEvalTaskBridge", () => {
    renderToolbar();
    expect(ids()).toContain("run-prompt");
    expect(ids()).not.toContain("run-eval-task");
    expect((h.actions ?? []).map((a) => a.label)).not.toContain(
      "Run eval task",
    );
    expect(screen.queryByTestId("eval-task-bridge")).toBeNull();
  });

  it("also omits Run eval task when scenario features are hidden", () => {
    renderToolbar({ hideScenarioFeatures: true });
    expect(ids()).not.toContain("run-prompt");
    expect(ids()).not.toContain("run-eval-task");
    expect(screen.queryByTestId("eval-task-bridge")).toBeNull();
  });

  it("keeps Add rows as the pinned primary button and folds Run prompt when narrow", () => {
    renderToolbar();
    const addRow = h.actions.find((a) => a.id === "addRow");
    expect(addRow.priority).toBe(1);
    render(addRow.render());
    const btn = screen.getByTestId("add-rows-button");
    expect(btn).toHaveClass("MuiButton-contained");
    expect(btn).toHaveAttribute("aria-haspopup", "dialog");
    expect(btn).toHaveTextContent("Add rows");

    const widths = Object.fromEntries(
      h.actions.map((a) => [a.id, { full: 100 }]),
    );
    const fit = fitActions(h.actions, widths, 300);
    expect(fit.shown).toEqual(expect.arrayContaining(["view", "addRow"]));
    expect(fit.overflow).toContain("run-prompt");
  });
});

describe("insertAfterRunPrompt", () => {
  const x = { id: "x" };
  it("inserts after run-prompt", () => {
    expect(
      insertAfterRunPrompt(
        [{ id: "a" }, { id: "run-prompt" }, { id: "b" }],
        x,
      ).map((a) => a.id),
    ).toEqual(["a", "run-prompt", "x", "b"]);
  });
  it("appends when run-prompt is absent", () => {
    expect(
      insertAfterRunPrompt([{ id: "a" }, { id: "b" }], x).map((a) => a.id),
    ).toEqual(["a", "b", "x"]);
  });
});
