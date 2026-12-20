// A failed datasets list read shows an error with Try again
// FR-DATASETS-B01: a brand-new workspace (no datasets) opens on the first-run
// screen even when folders are on, and "No datasets on this page" is left for
// a workspace that has datasets. Data hooks and unrelated panels are stubbed;
// the page, its empty states and the shared empty-state components are real.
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
    caps: base,
    data: null,
    inventory: null,
  };
});

vi.mock("../realBackendCaps", async (importOriginal) => ({
  ...(await importOriginal()),
  datasetCaps: () => h.caps,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: h.request, post: h.request, delete: h.request },
  endpoints: { develop: { getDatasets: () => "/get-datasets" } },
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
  // eslint-disable-next-line react/prop-types
  ViewMenu: ({ disabled }) => (
    <div data-testid="view-menu" data-disabled={String(Boolean(disabled))} />
  ),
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
vi.mock("../DatasetListCells", () => ({ RowMenuList: h.Null }));
vi.mock("../datasetListColumns", async (importOriginal) => ({
  ...(await importOriginal()),
  datasetListColumns: (args) => {
    h.columns(args);
    return [];
  },
}));
vi.mock("../organize/DatasetListControls", () => ({
  DatasetFilterChips: h.Null,
  // eslint-disable-next-line react/prop-types
  DatasetListControls: ({ disabled }) => (
    <div
      data-testid="list-controls"
      data-disabled={String(Boolean(disabled))}
    />
  ),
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

const failure = () =>
  Object.assign(new Error("Request failed with status code 500"), {
    statusCode: 500,
    response: { status: 500, data: { result: "boom" } },
  });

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
  h.request.mockReset().mockRejectedValue(failure());
  // The app's one retry, without its one-second wait.
  client = new QueryClient({
    defaultOptions: { queries: { retry: 1, retryDelay: 1, gcTime: 0 } },
  });
  client.setQueryData(["capabilities"], {
    data: { features: { dataset_stars: { allowed: true } } },
  });
  h.inventory = { folders: [], all_count: 3, starred_count: 0 };
});
afterEach(() => {
  cleanup();
  client.clear();
  h.caps = h.base;
  h.inventory = null;
});

describe("datasets list when its read fails", () => {
  it("shows a plain error with Try again in place of the loading skeleton", async () => {
    mount();
    expect(await screen.findByText("Couldn't load datasets")).toBeVisible();
    expect(screen.getByText("Try again in a moment.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    // No status code, raw message or JSON, and no skeleton left behind.
    const alert = screen.getByRole("alert");
    expect(alert.textContent).not.toMatch(/500|boom|status code|\{/);
    expect(document.querySelector(".MuiSkeleton-root")).toBeNull();
  });

  it("turns search, filter and group off while the list is in error, and back on after", async () => {
    h.caps = { ...h.base, listFilters: true };
    mount();
    await screen.findByText("Couldn't load datasets");
    expect(screen.getByLabelText("Search datasets")).toBeDisabled();
    expect(screen.getByTestId("list-controls")).toHaveAttribute(
      "data-disabled",
      "true",
    );
    h.request.mockReset().mockResolvedValue({
      data: {
        result: {
          datasets: [{ id: "d1", name: "support-qa", row_count: 3 }],
          total_count: 1,
          total_pages: 1,
        },
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await screen.findByText("support-qa");
    expect(screen.getByLabelText("Search datasets")).not.toBeDisabled();
    expect(screen.getByTestId("list-controls")).toHaveAttribute(
      "data-disabled",
      "false",
    );
  });

  it("turns search, Filter, Group and View off together, and search has no grey fill", async () => {
    h.caps = { ...h.base, listFilters: true };
    mount();
    await screen.findByText("Couldn't load datasets");
    const input = screen.getByLabelText("Search datasets");
    expect(input).toBeDisabled();
    expect(screen.getByTestId("list-controls")).toHaveAttribute(
      "data-disabled",
      "true",
    );
    expect(screen.getByTestId("view-menu")).toHaveAttribute(
      "data-disabled",
      "true",
    );
    // Faded like the Filter and Group buttons, not filled grey.
    const root = input.closest(".MuiOutlinedInput-root");
    expect(root.className).toContain("Mui-disabled");
    expect(["", "transparent", "rgba(0, 0, 0, 0)"]).toContain(
      getComputedStyle(root).backgroundColor,
    );
  });

  it("shows a header row in the loading skeleton", () => {
    h.request.mockReset().mockReturnValue(new Promise(() => {}));
    mount();
    const loading = screen.getByLabelText("Loading datasets");
    expect(
      loading.querySelector('[data-testid="list-skeleton-header"]'),
    ).not.toBeNull();
  });

  it("has no R key hint on Try again", async () => {
    mount();
    const retry = await screen.findByRole("button", { name: "Try again" });
    expect(retry.textContent).toBe("Try again");
  });

  it("Try again reads the list again and shows the datasets once it answers", async () => {
    mount();
    const retry = await screen.findByRole("button", { name: "Try again" });
    h.request.mockReset().mockResolvedValue({
      data: {
        result: {
          datasets: [{ id: "d1", name: "support-qa", row_count: 3 }],
          total_count: 1,
          total_pages: 1,
        },
      },
    });
    fireEvent.click(retry);
    expect(await screen.findByText("support-qa")).toBeVisible();
    expect(screen.queryByText("Couldn't load datasets")).toBeNull();
  });
});
