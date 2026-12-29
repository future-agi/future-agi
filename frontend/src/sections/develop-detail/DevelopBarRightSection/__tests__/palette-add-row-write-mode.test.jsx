// Go-live: the palette's Add row follows the Row view's write mode. When field
// edits go through update_cell_value/ (classic), a staged `new-` row could
// never take a value, so Add row persists through add_empty_rows instead.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useChangeSetStore } from "../../DataTab/Versions/changeSetStore";

const { h, Null } = vi.hoisted(() => ({
  h: {
    commands: [],
    post: null,
    refresh: null,
    openRow: null,
    classicWrites: null,
  },
  Null: () => null,
}));

vi.mock(
  "src/sections/common/CommandPalette/commandRegistry",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRegisterCommands: (id, commands) => {
      if (id === "dataset-grid-actions") h.commands = commands;
    },
  }),
);
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    post: (...args) => h.post(...args),
    get: () => new Promise(() => {}),
  },
}));
vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => ({
  ...(await importOriginal()),
  gridWritesClassic: () => false,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/dataAccessGate",
  async (importOriginal) => ({
    ...(await importOriginal()),
    usesClassicDatasetWrites: (...args) => h.classicWrites(...args),
  }),
);
vi.mock("src/sections/common/ux/oneview/ActionBar", () => ({ default: Null }));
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
  useDevelopDetailContext: () => ({ refreshGrid: h.refresh }),
}));
vi.mock("../../DataTab/DatapointDrawerV2/useRowViewUrl", () => ({
  default: () => ({ openRow: h.openRow }),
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
vi.mock("src/sections/common/Values/SchemaDrawer", () => ({
  default: Null,
}));

import DevelopDataRightSection from "../DevelopDataRightSection";

const DATASET = "ds-blank-row";

const renderToolbar = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/develop/${DATASET}`]}>
        <Routes>
          <Route
            path="/develop/:dataset"
            element={<DevelopDataRightSection />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};
const addRow = () => h.commands.find((c) => c.id === "grid.addRow");

beforeEach(() => {
  setLaunchOverrideForTest({ launch: false });
  useChangeSetStore.setState({ sets: {} });
  h.commands = [];
  h.post = vi.fn(() => Promise.resolve({ data: { status: true } }));
  h.refresh = vi.fn();
  h.openRow = vi.fn();
  h.classicWrites = vi.fn();
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("palette Add row write mode", () => {
  it("posts add_empty_rows and stages nothing when field edits are classic", async () => {
    h.classicWrites.mockReturnValue(true);
    renderToolbar();

    act(() => addRow().run());

    expect(h.classicWrites).toHaveBeenCalledWith(
      false,
      expect.objectContaining({ develop: expect.any(Object) }),
    );
    expect(h.post).toHaveBeenCalledWith(expect.stringContaining(DATASET), {
      num_rows: 1,
    });
    await waitFor(() => expect(h.refresh).toHaveBeenCalled());
    expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([]);
    expect(h.openRow).not.toHaveBeenCalled();
  });

  it("stages a pending row when versioned writes are on", () => {
    h.classicWrites.mockReturnValue(false);
    renderToolbar();

    act(() => addRow().run());

    expect(h.post).not.toHaveBeenCalled();
    expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([
      expect.objectContaining({ op: "add_row", cells: {} }),
    ]);
    expect(h.openRow).toHaveBeenCalledWith(expect.stringMatching(/^new-/));
  });
});
