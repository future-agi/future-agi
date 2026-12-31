// DSX-WALK-GRID-11: while a `?version=` link resolves or is unavailable the
// live page-0 table is not read, so the toolbar must still refuse writes
// with its read-only reason. An available version reads as today.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { render as renderInApp } from "src/utils/test-utils";

const { h, Null } = vi.hoisted(() => ({
  h: { actions: null, exportProps: null },
  Null: () => null,
}));

// N1 answers only from the seeded cache; an unseeded read stays pending.
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    default: { ...real.default, get: vi.fn(() => new Promise(() => {})) },
  };
});
vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const real = await importOriginal();
  return {
    ...real,
    datasetCaps: () => ({ ...real.datasetCaps(), saveVersion: true }),
  };
});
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
  DatasetExportDialog: (props) => {
    h.exportProps = props;
    return null;
  },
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
import DevelopDataRightSection from "../DevelopDataRightSection";
import { getDatasetQueryKey } from "src/api/develop/develop-detail";
import { datasetVersionsKey } from "src/api/develop/dataset-versions";

const versionsAnswer = (numbers, latest) => ({
  data: {
    status: true,
    result: {
      versions: numbers.map((number) => ({
        id: `v${number}`,
        number,
        is_latest: number === latest,
      })),
      offset: 0,
      limit: 100,
      has_more: false,
    },
  },
});
// The latest table read names no version (get-dataset-table's metadata,
// model_hub/views/develop_dataset.py); only the versions list does.
const liveTable = () => ({
  data: {
    result: {
      table: [{ row_id: "r1", order: 0 }],
      column_config: [],
      metadata: {
        dataset_name: "Support",
        total_rows: 1,
        total_pages: 1,
        page_size: 30,
        current_page_index: 0,
        has_more: false,
        next_page_index: null,
      },
    },
  },
});

const renderToolbar = (path, { table, versions } = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (table)
    client.setQueryData(getDatasetQueryKey("ds-1", 0, [], [], ""), table);
  if (versions) client.setQueryData(datasetVersionsKey("ds-1"), versions);
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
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
const addColumn = () => (h.actions ?? []).find((a) => a.id === "add-column");
// The bar draws Add rows itself (`render`): the button carries the state.
const addRowsButton = () => {
  renderInApp(h.actions.find((a) => a.id === "addRow").render());
  return screen.getByTestId("add-rows-button");
};

beforeEach(() => {
  setLaunchOverrideForTest({ launch: false });
  h.actions = null;
  h.exportProps = null;
});
afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

const READ_ONLY = (n) =>
  `Read-only: you are viewing v${n}. Back to latest to edit`;

describe("dataset toolbar under a version link", () => {
  it("refuses writes as read-only while the version resolves", () => {
    renderToolbar("/develop/ds-1?version=9");
    expect(addColumn()).toMatchObject({ disabled: true, reason: READ_ONLY(9) });
  });

  it("refuses writes as read-only when the version is unavailable", () => {
    renderToolbar("/develop/ds-1?version=9", {
      versions: versionsAnswer([6], 6),
    });
    expect(addColumn()).toMatchObject({ disabled: true, reason: READ_ONLY(9) });
  });

  it("stays read-only on an older version opened after the latest rows", () => {
    renderToolbar("/develop/ds-1?version=5", {
      table: liveTable(),
      versions: versionsAnswer([6, 5], 6),
    });
    expect(addColumn()).toMatchObject({ disabled: true, reason: READ_ONLY(5) });
    // Download exports the version on screen, not the latest rows.
    expect(h.exportProps.versionNumber).toBe(5);
  });

  it("does not call a link to the latest version read-only", () => {
    renderToolbar("/develop/ds-1?version=9", {
      table: liveTable(),
      versions: versionsAnswer([9], 9),
    });
    expect(addColumn()).toBeDefined();
    expect(addColumn().reason ?? "").not.toMatch(/Read-only/);
    expect(h.exportProps.versionNumber).toBeNull();
    expect(addRowsButton()).toBeEnabled();
  });

  it("disables Add rows on a historical version even when table metadata omits version", () => {
    renderToolbar("/develop/ds-1?version=1", {
      table: liveTable(),
      versions: versionsAnswer([2, 1], 2),
    });
    expect(addRowsButton()).toBeDisabled();
    expect(addColumn()).toMatchObject({ disabled: true, reason: READ_ONLY(1) });
  });
});
