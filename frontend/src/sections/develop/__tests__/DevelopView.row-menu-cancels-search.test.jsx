import React, { Suspense, lazy } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider } from "@mui/material/styles";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { evalPresentationTheme } from "src/sections/evals/components/__tests__/evalPresentationTheme";
import { isSurfaceShown } from "src/launch/launchSwitch";
import DevelopView from "../DevelopView";

const h = vi.hoisted(() => ({
  data: null,
  real: true,
  noop: () => {},
  Null: () => null,
}));
vi.mock("src/utils/axios", () => ({
  default: { delete: vi.fn() },
  endpoints: { develop: { deleteDataset: () => "/datasets/delete" } },
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: h.noop,
  handleOnDocsClicked: h.noop,
  Events: {},
  PropertyName: {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color", () => ({ default: h.Null }));
vi.mock("../hooks/useDatasetListQuery", () => ({
  useDatasetListQuery: () => ({
    data: h.data,
    isLoading: false,
    isError: false,
    refetch: h.noop,
  }),
  queryErrorSentence: () => null,
}));
vi.mock("../realBackendCaps", async (original) => ({
  ...(await original()),
  // Real backend: the list drops both experiment doors and the row menu adds
  // its own. Prototype: the list passes its own doors down.
  datasetCaps: () =>
    h.real
      ? { real: true, searchScope: "name" }
      : { real: false, searchScope: "full", openOnExperimentsTab: true },
}));
vi.mock("../hooks/useDatasetStars", () => ({ default: h.noop }));
vi.mock("../hooks/useGroupCollapse", () => ({ default: () => [[], h.noop] }));
vi.mock("../organize/useDatasetOrganize", () => ({
  default: () => ({ openFor: h.noop }),
}));
vi.mock("../organize/useFolderActions", () => ({ default: () => ({}) }));
vi.mock("../organize/realFolderApi", () => ({
  useRealFolderInventory: () => ({}),
}));
vi.mock("src/api/develop/dataset-org", () => ({
  useDatasetStar: () => ({ mutateAsync: h.noop }),
  errorSentence: () => "Unexpected error",
}));
vi.mock("src/sections/common/ux/oneview/useColumnLayout", () => ({
  default: () => ({
    columns: [],
    catalog: [],
    visibleIds: ["name"],
    canMoveBy: () => ({ ok: false }),
  }),
}));
vi.mock("src/sections/common/ux/oneview/ViewMenu", () => ({
  ViewMenu: h.Null,
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({
  default: h.noop,
  openShortcutSheet: h.noop,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: h.noop,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunExperimentStore: {
    getState: () => ({ initiateCreateMode: h.noop }),
  },
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/classicWrites", () => ({
  cloneDatasetClassic: h.noop,
  refusalSentence: h.noop,
}));
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: h.Null,
}));
vi.mock("../AddDatasetDrawer/AddDatasetDrawer", () => ({ default: h.Null }));
vi.mock("../DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("../organize/DatasetSettingsDialog", () => ({ default: h.Null }));
vi.mock("../datasetListColumns", () => ({
  datasetListColumns: () => [
    { id: "name", accessorKey: "name", header: "Name" },
  ],
}));
vi.mock("../organize/DatasetListControls", () => ({
  DatasetFilterChips: h.Null,
  DatasetListControls: h.Null,
}));
vi.mock("../organize/FolderRail", () => ({ default: h.Null }));
vi.mock("../organize/FolderBreadcrumb", () => ({ default: h.Null }));
vi.mock("../organize/orgColumns", () => ({ datasetOrgColumns: () => [] }));

/* eslint-disable react/prop-types */
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("../organize/FolderDnd", () => ({
  FolderDndProvider: ({ children }) => children,
}));
// The real grid calls onRowContextMenu(params.row, event) on right-click;
// one button per row does the same.
vi.mock("src/components/data-table", async (importOriginal) => ({
  ...(await importOriginal()),
  DataTable: ({ data, onRowContextMenu }) => (
    <section aria-label="Dataset rows">
      {data.map((row) => (
        <button
          key={row.id}
          type="button"
          onContextMenu={(e) => onRowContextMenu(row, e)}
        >
          {row.name}
        </button>
      ))}
    </section>
  ),
  DataTablePagination: () => null,
}));
/* eslint-enable react/prop-types */

// The dataset page never finishes loading, so the list stays mounted but hidden.
const Never = lazy(() => new Promise(() => {}));
const probe = { pathname: null, search: null };
function Probe() {
  const location = useLocation();
  probe.pathname = location.pathname;
  probe.search = location.search;
  return null;
}

let client;
beforeEach(() => {
  h.real = true;
  window.localStorage.clear();
  window.sessionStorage.clear();
  h.data = {
    items: [{ id: "dataset-a", name: "Dataset A", numberOfExperiments: 0 }],
    total: 1,
  };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  vi.useFakeTimers({
    toFake: ["setTimeout", "clearTimeout"],
    shouldAdvanceTime: false,
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.useRealTimers();
});

function renderList() {
  render(
    <ThemeProvider theme={evalPresentationTheme("light")}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <Probe />
          <Suspense fallback={null}>
            <Routes>
              <Route path="/dashboard/develop" element={<DevelopView />} />
              <Route path="/dashboard/develop/:dataset" element={<Never />} />
            </Routes>
          </Suspense>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

// Types a search, then uses a row menu door inside the 250 ms debounce.
function searchThenUseDoor(label) {
  fireEvent.change(screen.getByRole("textbox", { name: "Search datasets" }), {
    target: { value: "Dataset A" },
  });
  fireEvent.contextMenu(screen.getByRole("button", { name: "Dataset A" }));
  fireEvent.click(screen.getByRole("menuitem", { name: label }));
}

const DOORS = [
  {
    mode: "real backend",
    real: true,
    label: "Open experiments",
    search: "?tab=experiments",
  },
  {
    mode: "real backend",
    real: true,
    label: "New experiment…",
    search: "?tab=data&new_experiment=1",
  },
  {
    mode: "prototype",
    real: false,
    label: "Open experiments",
    search: "?tab=experiments",
  },
  {
    mode: "prototype",
    real: false,
    label: "New experiment…",
    search: "?tab=data",
  },
];

describe("dataset list search and the row menu's experiment doors", () => {
  it("shows the classic experiment doors in this test build", () => {
    expect(isSurfaceShown("exp.classic")).toBe(true);
  });

  it.each(DOORS)(
    "$mode: $label during the search debounce keeps the dataset open",
    ({ real, label, search }) => {
      h.real = real;
      renderList();

      searchThenUseDoor(label);
      // The door really navigated: the bug is what happens after the debounce.
      expect(probe.pathname).toBe("/dashboard/develop/dataset-a");
      expect(probe.search).toBe(search);

      act(() => {
        vi.advanceTimersByTime(300);
      });

      expect(probe.pathname).toBe("/dashboard/develop/dataset-a");
      expect(probe.search).toBe(search);
    },
  );
});
