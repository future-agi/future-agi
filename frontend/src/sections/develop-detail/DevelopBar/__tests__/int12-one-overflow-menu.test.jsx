// Step 20: the dataset page has one overflow menu on the Data tab. The
// header's `⋯` (Compare datasets, Optimize, Dataset settings, Duplicate,
// Copy dataset id, Delete) folds into the toolbar's `More ▾`, at 390 and
// at 1440. Without the Data tab toolbar (other tabs) the header keeps `⋯`.
// Real header, real toolbar, real More menu.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { getDatasetQueryKey } from "src/api/develop/develop-detail";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import {
  useAddColumnDrawerStore,
  useDatasetOriginStore,
  useDevelopSelectedRowsStore,
  useRunEvaluationStore,
} from "src/sections/develop-detail/states";
import DevelopDataRightSection from "src/sections/develop-detail/DevelopBarRightSection/DevelopDataRightSection";
import DatasetHeaderBar from "../DatasetHeaderBar";

const fixture = vi.hoisted(() => ({
  exportDialog: vi.fn(),
  schemaDrawer: vi.fn(),
  viewMenu: vi.fn(),
  noop: () => {},
  Null: () => null,
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: fixture.noop,
}));
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: fixture.Null,
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    isSurfaceShown: (id) =>
      id === "dataset.schema" || actual.isSurfaceShown(id),
  };
});
vi.mock(
  "src/sections/common/Access/useDatasetAccess",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({
      can: { edit: true, run: true, download: true },
      reason: () => "",
    }),
  }),
);
vi.mock("src/sections/common/ux/oneview/ViewMenu", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (props) => {
    fixture.viewMenu(props);
    return null;
  },
}));
vi.mock(
  "src/sections/common/CommandPalette/commandRegistry",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRegisterCommands: fixture.noop,
  }),
);
vi.mock("src/sections/common/export/ExportDialog", async (importOriginal) => ({
  ...(await importOriginal()),
  DatasetExportDialog: (props) => {
    fixture.exportDialog(props);
    return null;
  },
}));
vi.mock("src/sections/common/Values/SchemaDrawer", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (props) => {
    fixture.schemaDrawer(props);
    return null;
  },
}));
vi.mock(
  "src/sections/develop/AddRowDrawer/AddRowDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop/AddRowDrawer/EditSyntheticData/SyntheticSummaryDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop-detail/AddColumn/AddColumnDrawer",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop-detail/DevelopBarRightSection/DevelopDataSelectionActive",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: fixture.Null,
  }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DataGrid/useDataToolbarView",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({
      gridView: { density: "comfortable", setDensity: fixture.noop },
      viewState: {},
      applyView: fixture.noop,
      resetView: fixture.noop,
    }),
  }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DataGrid/useDataGridLayout",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({ isDefault: true }),
  }),
);
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({ openRow: fixture.noop }),
  }),
);

// The header's own data and dialogs (not under test here).
vi.mock("src/sections/common/ux/toast", () => ({ notify: () => {} }));
vi.mock("src/sections/develop/hooks/useDatasetsList", () => ({
  useDatasetsList: () => ({
    data: {
      items: [
        {
          id: "one-overflow-dataset",
          name: "Questions",
          numberOfDatapoints: 4,
        },
      ],
    },
  }),
}));
vi.mock("src/sections/develop/organize/useDatasetDetails", () => ({
  useDatasetDetails: () => ({ data: { name: "Questions" } }),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/api/develop/dataset-access", () => ({
  useRequestDatasetAccess: () => ({ mutate: () => {}, isPending: false }),
}));
vi.mock("src/sections/develop/DuplicateDataset/DuplicateDataset", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/DatasetSelectDropDown", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/CompareDatasetDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop/organize/DatasetSettingsDialog", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/DataTab/Versions/DatasetVersionChip",
  () => ({
    default: () => null,
  }),
);
vi.mock("src/sections/develop-detail/Experiment/NewExperimentButton", () => ({
  default: () => <button type="button">New experiment</button>,
}));
vi.mock("src/sections/develop-detail/DevelopBar/ShareDatasetDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/DevelopBar/ScenariosLine", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/AddData/SavedSourcesChip", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/AddData/KbChangesBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  default: () => null,
}));

const DATASET_ID = "one-overflow-dataset";
const pageKey = getDatasetQueryKey(DATASET_ID, 0, [], [], "");
const page = (count) => ({
  data: {
    result: {
      table: Array.from({ length: count }, (_, i) => ({
        row_id: `row-${i + 1}`,
      })),
      column_config: [],
      metadata: {
        total_rows: count,
        dataset_name: "Questions",
        version: { number: 1 },
      },
    },
  },
});
let client;

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  useRunEvaluationStore.setState({ openRunEvaluation: false });
  useAddColumnDrawerStore.setState({ openAddColumnDrawer: false });
  useDevelopSelectedRowsStore.setState({ selectAll: false, toggledNodes: [] });
  useDatasetOriginStore.setState({ processingComplete: true });
  const noNetwork = () => {
    throw new Error("Unexpected network in toolbar regression");
  };
  vi.stubGlobal("fetch", vi.fn(noNetwork));
  vi.spyOn(XMLHttpRequest.prototype, "open").mockImplementation(noNetwork);
});

const originalMatchMedia = window.matchMedia;
afterEach(() => {
  cleanup();
  client.clear();
  useDatasetOriginStore.setState({ processingComplete: false });
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  window.matchMedia = originalMatchMedia;
});

function mountPage({ toolbar = true } = {}) {
  renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/dashboard/develop/:dataset"
          element={
            <>
              <DatasetHeaderBar currentTab={toolbar ? "data" : "summary"} />
              {toolbar ? <DevelopDataRightSection /> : null}
            </>
          }
        />
      </Routes>
    </QueryClientProvider>,
    { route: `/dashboard/develop/${DATASET_ID}` },
  );
}

describe("one overflow menu on the dataset Data tab", () => {
  it.each([390, 1440])(
    "at %i px the header has no ⋯ and More holds the dataset actions",
    async (width) => {
      installViewport(width);
      mountPage();
      await act(async () => {
        client.setQueryData(pageKey, page(4));
      });
      expect(
        screen.queryByRole("button", { name: "More dataset actions" }),
      ).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "More actions" }));
      expect(
        await screen.findByRole("menuitem", { name: /^Duplicate/ }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("menuitem", { name: /^Copy dataset id/ }),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("menuitem", { name: /^Delete/ }),
      ).toBeInTheDocument();
      // The toolbar's own rows are still there.
      expect(
        screen.getByRole("menuitem", { name: /^Download/ }),
      ).toBeInTheDocument();
      // Delete stays the last row.
      const rows = screen.getAllByRole("menuitem");
      expect(rows[rows.length - 1]).toHaveTextContent(/^Delete/);
    },
  );

  it("a dataset row in More runs the header's action", async () => {
    installViewport(1440);
    const write = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText: write },
    });
    mountPage();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: /^Copy dataset id/ }),
    );
    await waitFor(() => expect(write).toHaveBeenCalledWith(DATASET_ID));
  });

  it("without the Data tab toolbar the header keeps its ⋯", () => {
    installViewport(1440);
    mountPage({ toolbar: false });
    expect(
      screen.getByRole("button", { name: "More dataset actions" }),
    ).toBeInTheDocument();
  });
});
