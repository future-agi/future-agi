// The dataset toolbar carries `Run eval task ▾` right after Run prompt,
// in its own row; it used to sit alone in a bar under the toolbar. It is the
// toolbar's one filled (primary) button; Add rows is a text action.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "src/utils/test-utils";
import { QueryClient } from "@tanstack/react-query";
import { Route, Routes, useLocation } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const { h, Null } = vi.hoisted(() => ({
  h: { actions: null, sx: null },
  Null: () => null,
}));

vi.mock("src/sections/common/ux/oneview/ActionBar", () => ({
  default: ({ actions, sx }) => {
    h.actions = actions;
    h.sx = sx;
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
      <Route path="*" element={<Where />} />
    </Routes>,
    { queryClient: client },
  );
};
const Where = () => {
  const loc = useLocation();
  return <div data-testid="where">{`${loc.pathname}${loc.search}`}</div>;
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

  it("is the toolbar's inline primary menu action", () => {
    renderToolbar();
    const a = evalTask();
    expect(a.label).toBe("Run eval task");
    expect(a.priority).toBe(2);
    expect(a.inMore).toBeFalsy();
    expect(a.variant).toBe("primary");
    expect(a.menu.map((m) => m.label)).toEqual([
      "New eval task for this dataset",
      "Attach & run existing task",
    ]);
  });

  it("is the only primary action in the toolbar", () => {
    renderToolbar();
    const primaries = h.actions.filter((a) => a.variant === "primary");
    expect(primaries.map((a) => a.id)).toEqual(["run-eval-task"]);
  });

  it("renders Add rows as a text button, not filled", () => {
    renderToolbar();
    const addRow = h.actions.find((a) => a.id === "addRow");
    expect(addRow.variant).toBeUndefined();
    render(addRow.render());
    const btn = screen.getByTestId("add-rows-button");
    expect(btn).toHaveClass("MuiButton-text");
    expect(btn).not.toHaveClass("MuiButton-contained");
    expect(btn).toHaveAttribute("aria-haspopup", "dialog");
    expect(btn).toHaveTextContent("Add rows");
  });

  it("stays inline when narrow while Run prompt folds into More", () => {
    renderToolbar();
    const widths = Object.fromEntries(
      h.actions.map((a) => [a.id, { full: 100 }]),
    );
    const fit = fitActions(h.actions, widths, 330);
    expect(fit.shown).toContain("run-eval-task");
    expect(fit.overflow).toContain("run-prompt");
  });

  it("folds Run prompt first, then Add rows, never View or Run eval task", () => {
    renderToolbar();
    const widths = Object.fromEntries(
      h.actions.map((a) => [a.id, { full: 100 }]),
    );
    // Room for three: Run prompt goes first, Add rows stays.
    const roomy = fitActions(h.actions, widths, 460);
    expect(roomy.shown).toEqual(
      expect.arrayContaining(["view", "addRow", "run-eval-task"]),
    );
    expect(roomy.overflow).toContain("run-prompt");
    // Room for two: Add rows folds into More too; nothing pinned is lost.
    const tight = fitActions(h.actions, widths, 300);
    expect(tight.shown).toEqual(
      expect.arrayContaining(["view", "run-eval-task"]),
    );
    expect(tight.overflow).toEqual(
      expect.arrayContaining(["addRow", "run-prompt"]),
    );
  });

  it("keeps a working Add rows row for More when it folds", () => {
    renderToolbar();
    const addRow = h.actions.find((a) => a.id === "addRow");
    expect(addRow.priority).toBe(2);
    expect(addRow.icon).toBeTruthy();
    expect(typeof addRow.run).toBe("function");
    // The More row is disabled exactly when the inline button is.
    render(addRow.render());
    expect(Boolean(addRow.disabled)).toBe(
      screen.getByTestId("add-rows-button").disabled,
    );
  });

  it("gives the bar room for View, Add rows, Run eval task and More", () => {
    // Run eval task is pinned (primary), so at 1280px and below the bar
    // must still fit View (+ `N hidden`), Add rows, it and More (~395px).
    renderToolbar();
    const floor = Number(/max\((\d+)px/.exec(h.sx.maxWidth)?.[1]);
    expect(floor).toBeGreaterThanOrEqual(420);
    expect(h.sx.maxWidth).toContain("calc(100vw - 940px)");
  });

  it("opens the attach dialog only once Attach is picked", () => {
    renderToolbar();
    expect(screen.queryByTestId("eval-task-bridge")).toBeNull();
    act(() =>
      evalTask()
        .menu.find((m) => m.id === "attach")
        .run(),
    );
    expect(screen.getByTestId("eval-task-bridge")).toBeInTheDocument();
  });

  it("goes straight to Eval Task creation for this dataset from New", () => {
    renderToolbar();
    act(() =>
      evalTask()
        .menu.find((m) => m.id === "new")
        .run(),
    );
    const where = screen.getByTestId("where").textContent;
    expect(where).toMatch(/source=dataset/);
    expect(where).toMatch(/datasetId=ds-1/);
    expect(screen.queryByTestId("eval-task-bridge")).toBeNull();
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
