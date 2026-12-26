// Datasets first-run screen at 390 px: the code quickstart prints no loopback
// (dev build) API address, and nothing in the screen is wider than the phone.
// Same stubs as DevelopView.first-run.test.jsx; the page and the empty-state
// components are real.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderWithRouter, screen } from "src/utils/test-utils";
import DevelopView from "./DevelopView";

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
    caps: base,
    data: null,
    inventory: null,
  };
});

vi.mock("./realBackendCaps", async (importOriginal) => ({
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
vi.mock("./hooks/useDatasetListQuery", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetListQuery: (args) => {
    h.listQuery(args);
    return {
      data: h.data,
      isLoading: false,
      isError: false,
      refetch: h.noop,
    };
  },
  queryErrorSentence: () => null,
}));
vi.mock("./organize/realFolderApi", () => ({
  useRealFolderInventory: () => ({
    data: h.inventory,
    isError: false,
    refetch: h.noop,
  }),
}));
vi.mock("./hooks/useDatasetStars", () => ({ default: h.noop }));
vi.mock("./hooks/useGroupCollapse", () => ({
  default: () => [new Set(), h.noop],
}));
vi.mock("./organize/useDatasetOrganize", () => ({
  default: () => ({ openFor: h.noop }),
}));
vi.mock("./organize/useFolderActions", () => ({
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
vi.mock("./DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("./organize/DatasetSettingsDialog", () => ({ default: h.Null }));
vi.mock("./DatasetListCells", () => ({ RowMenuList: h.Null }));
vi.mock("./datasetListColumns", async (importOriginal) => ({
  ...(await importOriginal()),
  datasetListColumns: (args) => {
    h.columns(args);
    return [];
  },
}));
vi.mock("./organize/DatasetListControls", () => ({
  DatasetFilterChips: h.Null,
  DatasetListControls: h.Null,
}));
vi.mock("./organize/FolderBreadcrumb", () => ({ default: h.Null }));
vi.mock("./organize/orgColumns", () => ({ datasetOrgColumns: () => [] }));
vi.mock("./organize/FolderRail", async (importOriginal) => ({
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
vi.mock("./organize/FolderDnd", () => ({
  FolderDndProvider: ({ children }) => <>{children}</>,
}));
vi.mock("./AddDatasetDrawer/AddDatasetDrawer", () => ({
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

const atWidth = (px) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const matches =
      Boolean(max || min) &&
      (!max || px <= Number(max[1])) &&
      (!min || px >= Number(min[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    };
  };
};

let client;
const mount = () =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <DevelopView />
    </QueryClientProvider>,
    { route: "/dashboard/develop" },
  );

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  h.request.mockReset().mockImplementation(() => {
    throw new Error("Network is forbidden in this test");
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  client.setQueryData(["capabilities"], {
    data: { features: { dataset_stars: { allowed: true } } },
  });
  atWidth(390);
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    value: 390,
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  h.caps = h.base;
  h.data = null;
  h.inventory = null;
});

const LOOPBACK = /localhost|127\.0\.0\.1|\[::1\]|0\.0\.0\.0/i;

describe("datasets first-run screen at 390 px", () => {
  it("prints no loopback API address in the code quickstart", () => {
    h.data = { items: [], total: 0, folders: [] };
    h.inventory = { folders: [], all_count: 0, starred_count: 0 };
    mount();

    expect(screen.getByText("Add your first dataset")).toBeVisible();
    const pre = document.querySelector("pre");
    expect(pre).not.toBeNull();
    // The snippet still creates a dataset from code, and has content.
    expect(pre.textContent).toContain("client.datasets.create");
    expect(pre.textContent).not.toMatch(LOOPBACK);
    expect(document.body.textContent).not.toMatch(LOOPBACK);
  });

  it("keeps the code block inside the phone: no fixed width over 390, long lines scroll in the block", () => {
    h.data = { items: [], total: 0, folders: [] };
    h.inventory = { folders: [], all_count: 0, starred_count: 0 };
    mount();

    const pre = document.querySelector("pre");
    expect(getComputedStyle(pre).overflowX).toMatch(/auto|scroll/);
    const card = pre.closest("div[class*='MuiBox']").parentElement;
    for (let el = pre; el && el !== document.body; el = el.parentElement) {
      const { width, minWidth } = getComputedStyle(el);
      for (const v of [width, minWidth]) {
        if (/px$/.test(v)) expect(parseFloat(v)).toBeLessThanOrEqual(390);
      }
    }
    expect(card).toBeTruthy();
  });
});
