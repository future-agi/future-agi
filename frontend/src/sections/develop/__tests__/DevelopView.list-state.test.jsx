// The datasets list has exactly one visible state: loading (skeleton, no
// counts), empty (empty state), error (message and Retry, no counts) or rows
// (the table with its counts). Data hooks and unrelated panels are stubbed;
// the page, its states and the shared state components are real.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  within,
  waitFor,
} from "src/utils/test-utils";
import DevelopView from "../DevelopView";

const h = vi.hoisted(() => {
  // Staging today: the real backend with the folder rail and stars on. Set
  // here so the test does not depend on the build's launch switch.
  const base = Object.freeze({
    real: true,
    listFolders: true,
    listStars: true,
    searchScope: "name",
  });
  return {
    noop: () => {},
    Null: () => null,
    request: vi.fn(),
    listQuery: vi.fn(),
    columns: vi.fn(),
    rail: vi.fn(),
    base,
    refetch: vi.fn(),
    caps: base,
    data: null,
    inventory: null,
    status: { isLoading: false, isError: false, error: null },
  };
});

vi.mock("../realBackendCaps", async (importOriginal) => ({
  ...(await importOriginal()),
  datasetCaps: () => h.caps,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: h.request, post: h.request, delete: h.request },
  endpoints: {},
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
vi.mock("../hooks/useDatasetListQuery", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetListQuery: (args) => {
    h.listQuery(args);
    return {
      data: h.data,
      isLoading: h.status.isLoading,
      isError: h.status.isError,
      error: h.status.error,
      refetch: h.refetch,
    };
  },
  queryErrorSentence: () => null,
}));
vi.mock("../organize/realFolderApi", () => ({
  useRealFolderInventory: () => ({
    data: h.inventory,
    isError: false,
    refetch: h.noop,
  }),
}));
vi.mock("../hooks/useDatasetStars", () => ({ default: h.noop }));
vi.mock("../hooks/useGroupCollapse", () => ({
  default: () => [new Set(), h.noop],
}));
vi.mock("../organize/useDatasetOrganize", () => ({
  default: () => ({ openFor: h.noop }),
}));
vi.mock("../organize/useFolderActions", () => ({
  default: () => ({ open: h.noop }),
}));
vi.mock("src/api/develop/dataset-org", () => ({
  useDatasetStar: () => ({ mutateAsync: h.request }),
  errorSentence: () => "Unexpected error",
}));
vi.mock("src/sections/common/ux/oneview/useColumnLayout", () => ({
  default: () => ({ visibleIds: ["name"] }),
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
vi.mock("src/sections/common/ux/toast", () => ({ notify: h.noop }));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunExperimentStore: {},
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/classicWrites", () => ({
  cloneDatasetClassic: h.request,
  refusalSentence: h.noop,
}));
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: h.Null,
}));
vi.mock("../DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("../organize/DatasetSettingsDialog", () => ({ default: h.Null }));
vi.mock("../DatasetListCells", () => ({
  RowMenuList: h.Null,
  RowMenu: h.Null,
  TimeCell: h.Null,
  isUnchangedSinceCreated: () => true,
  VersionCell: h.Null,
}));
vi.mock("../datasetListColumns", async (importOriginal) => ({
  ...(await importOriginal()),
  datasetListColumns: (args) => {
    h.columns(args);
    return [];
  },
}));
vi.mock("../organize/DatasetListControls", () => ({
  DatasetFilterChips: h.Null,
  DatasetListControls: h.Null,
}));
vi.mock("../organize/FolderBreadcrumb", () => ({ default: h.Null }));
vi.mock("../organize/orgColumns", () => ({ datasetOrgColumns: () => [] }));
vi.mock("../organize/FolderRail", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (props) => {
    h.rail(props);
    return <nav data-testid="folder-rail" aria-label="Folders" />;
  },
}));

/* eslint-disable react/prop-types */
vi.mock("src/sections/common/ux/KeyHintTooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("../organize/FolderDnd", () => ({
  FolderDndProvider: ({ children }) => <>{children}</>,
}));
vi.mock("../AddDatasetDrawer/AddDatasetDrawer", () => ({
  default: ({ open }) =>
    open ? (
      <div data-testid="add-dataset-drawer">New dataset drawer</div>
    ) : null,
}));
// The grid itself is not under test: like the real one, it shows the page's
// empty content when it has no rows.
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, emptyContent }) => (
    <div data-testid="datasets-table">
      {data.length
        ? data.map((row) => <div key={row.id}>{row.name}</div>)
        : emptyContent}
    </div>
  ),
  DataTablePagination: () => null,
}));
/* eslint-enable react/prop-types */

const FIRST_RUN_BODY =
  /^A dataset holds the tasks you test your prompt or agent on\. /;

let client;
const mount = (route = "/dashboard/develop") =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <DevelopView />
    </QueryClientProvider>,
    { route },
  );

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  h.listQuery.mockClear();
  h.columns.mockClear();
  h.rail.mockClear();
  h.request.mockReset().mockImplementation(() => {
    throw new Error("Network is forbidden in this test");
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  client.setQueryData(["capabilities"], {
    data: { features: { dataset_stars: { allowed: true } } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  h.caps = h.base;
  h.data = null;
  h.inventory = null;
  h.status = { isLoading: false, isError: false, error: null };
});

const COUNT_LINE = /^\d+ datasets?$/;

describe("Datasets list shows one state", () => {
  const withRows = () => {
    h.data = {
      items: [
        { id: "a", name: "Golden" },
        { id: "b", name: "Support" },
      ],
      total: 2,
      folders: [],
    };
    h.inventory = { folders: [], all_count: 2, starred_count: 0 };
  };

  it("while loading shows the skeleton and no count line or rail", () => {
    h.status = { isLoading: true, isError: false, error: null };
    mount();
    expect(screen.getByLabelText("Loading datasets")).toBeInTheDocument();
    expect(screen.queryByText(COUNT_LINE)).toBeNull();
    expect(screen.queryByTestId("folder-rail")).toBeNull();
    expect(screen.queryByText("Add your first dataset")).toBeNull();
  });

  it("on a cold load shows the skeleton, not `0 datasets`, before the first answer", () => {
    // No answer yet and nothing reported as loading (the first render, or a
    // read that has not started): there is no list to count.
    h.data = null;
    h.inventory = {
      folders: [{ id: "f1", path: "support", count: 1, total: 1 }],
      all_count: 1,
      starred_count: 0,
    };
    mount();
    expect(screen.getByLabelText("Loading datasets")).toBeInTheDocument();
    expect(screen.queryByText("0 datasets")).toBeNull();
    expect(screen.queryByText(COUNT_LINE)).toBeNull();
    expect(screen.getByTestId("datasets-list-count")).toHaveTextContent(/^$/);
    expect(screen.queryByTestId("folder-rail")).toBeNull();
    expect(screen.queryByText("Add your first dataset")).toBeNull();
  });

  it("hides the folder rail while folder inventory is still out or empty, showing toolbar Starred instead", () => {
    withRows();
    h.inventory = null;
    mount();
    expect(screen.getByText("Golden")).toBeVisible();
    expect(screen.getByText("2 datasets")).toBeVisible();
    expect(screen.queryByTestId("folder-rail")).toBeNull();
    expect(screen.getByRole("button", { name: "Starred" })).toBeVisible();
    expect(h.columns.mock.lastCall[0].draggable).toBe(false);
  });

  it("shows the rail with its counts once folders exist", () => {
    withRows();
    h.inventory = {
      folders: [{ id: "f1", path: "support", count: 1, total: 1 }],
      all_count: 2,
      starred_count: 1,
    };
    mount();
    expect(screen.getByTestId("folder-rail")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Starred" })).toBeNull();
    const props = h.rail.mock.lastCall[0];
    expect(props.allCount).toBe(2);
    expect(props.starredCount).toBe(1);
    expect(props.noFolderCount).toBe(1);
    expect(h.columns.mock.lastCall[0].draggable).toBe(true);
  });

  it("when empty shows the empty state and no skeleton", () => {
    h.data = { items: [], total: 0, folders: [] };
    h.inventory = { folders: [], all_count: 0, starred_count: 0 };
    mount();
    expect(screen.getByText("Add your first dataset")).toBeVisible();
    expect(screen.queryByLabelText("Loading datasets")).toBeNull();
  });

  it("when the read failed shows the error with Try again and no count line or rail", () => {
    h.status = { isLoading: false, isError: true, error: new Error("boom") };
    h.inventory = { folders: [], all_count: 0, starred_count: 0 };
    mount();
    expect(screen.getByText(/Couldn.t load datasets/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /try again/i }));
    expect(h.refetch).toHaveBeenCalledTimes(1);
    expect(screen.queryByLabelText("Loading datasets")).toBeNull();
    expect(screen.queryByText(COUNT_LINE)).toBeNull();
    expect(screen.queryByTestId("folder-rail")).toBeNull();
    expect(screen.queryByText("Add your first dataset")).toBeNull();
  });

  it("with rows and no folders shows the table and count line without an empty rail or skeleton", () => {
    withRows();
    mount();
    expect(screen.getByText("Golden")).toBeVisible();
    expect(screen.getByText("2 datasets")).toBeVisible();
    expect(screen.queryByTestId("folder-rail")).toBeNull();
    expect(screen.queryByLabelText("Loading datasets")).toBeNull();
  });

  it("keeps the rows visible while a refetch is in flight", () => {
    withRows();
    h.status = { isLoading: true, isError: false, error: null };
    mount();
    expect(screen.getByText("Golden")).toBeVisible();
    expect(screen.queryByLabelText("Loading datasets")).toBeNull();
  });
});

const setPhone = (phone) => {
  window.matchMedia = (query) => ({
    matches: phone && query === "(max-width:639.95px)",
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
};

describe("Datasets list footer", () => {
  afterEach(() => {
    delete window.matchMedia;
  });
  const states = {
    loading: () => {
      h.status = { isLoading: true, isError: false, error: null };
    },
    error: () => {
      h.status = { isLoading: false, isError: true, error: new Error("boom") };
    },
    rows: () => {
      h.data = { items: [{ id: "a", name: "Golden" }], total: 1, folders: [] };
      h.inventory = { folders: [], all_count: 1, starred_count: 0 };
    },
  };

  it.each(["loading", "error"])(
    "on a phone hides the bare divider while %s",
    (state) => {
      setPhone(true);
      states[state]();
      mount();
      expect(
        getComputedStyle(screen.getByTestId("datasets-list-footer"))
          .borderTopWidth,
      ).not.toBe("1px");
    },
  );

  it("on a phone keeps the divider when there is a count to show", () => {
    setPhone(true);
    states.rows();
    mount();
    expect(
      getComputedStyle(screen.getByTestId("datasets-list-footer"))
        .borderTopWidth,
    ).toBe("1px");
  });

  it.each(["loading", "error", "rows"])(
    "keeps the shortcuts hint after a fixed-width count slot while %s",
    (state) => {
      states[state]();
      mount();
      expect(
        screen.getByRole("button", { name: /for shortcuts/ }),
      ).toBeInTheDocument();
      const slot = screen.getByTestId("datasets-list-count");
      expect(slot).toHaveStyle({ minWidth: "96px" });
    },
  );
});
