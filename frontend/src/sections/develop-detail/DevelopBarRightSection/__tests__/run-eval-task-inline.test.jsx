// The dataset toolbar carries `Run eval task ▾` right after Run prompt,
// in its own row; it used to sit alone in a bar under the toolbar.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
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
  default: ({ intent }) => (
    <div data-testid="eval-task-bridge" data-intent={intent} />
  ),
}));

import DevelopDataRightSection from "../DevelopDataRightSection";
import { insertAfterRunPrompt } from "../../DataTab/datasetEvalTaskAction";

const renderToolbar = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/develop/ds-1"]}>
        <Routes>
          <Route
            path="/develop/:dataset"
            element={<DevelopDataRightSection {...props} />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};
const ids = () => (h.actions ?? []).map((a) => a.id);
const evalTask = () => (h.actions ?? []).find((a) => a.id === "run-eval-task");

beforeEach(() => {
  setLaunchOverrideForTest({ launch: false });
  h.actions = null;
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("Run eval task in the dataset toolbar", () => {
  it("sits right after Run prompt in the toolbar's own row", () => {
    renderToolbar();
    const at = ids().indexOf("run-prompt");
    expect(at).toBeGreaterThan(-1);
    expect(ids()[at + 1]).toBe("run-eval-task");
  });

  it("is an inline menu action styled like Run prompt", () => {
    renderToolbar();
    const a = evalTask();
    expect(a.label).toBe("Run eval task");
    expect(a.priority).toBe(2);
    expect(a.inMore).toBeFalsy();
    expect(a.variant).toBeUndefined();
    expect(a.menu.map((m) => m.label)).toEqual([
      "New eval task for this dataset",
      "Attach & run existing task",
    ]);
  });

  it("mounts the eval-task bridge only once an option is picked", () => {
    renderToolbar();
    expect(screen.queryByTestId("eval-task-bridge")).toBeNull();
    act(() =>
      evalTask()
        .menu.find((m) => m.id === "attach")
        .run(),
    );
    expect(screen.getByTestId("eval-task-bridge").dataset.intent).toBe(
      "attach",
    );
  });

  it("still shows when Run prompt is hidden (scenario datasets)", () => {
    renderToolbar({ hideScenarioFeatures: true });
    expect(ids()).not.toContain("run-prompt");
    expect(ids()).toContain("run-eval-task");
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
