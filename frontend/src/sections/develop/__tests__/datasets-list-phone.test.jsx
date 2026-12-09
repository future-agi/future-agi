// The Datasets list on a phone (under 640 px): search takes its own full-width
// row, the secondary actions sit in a `More` menu with New dataset kept
// visible, and the rows are cards (name, rows, updated, version) rather than
// a cut-off table. Selection, delete and open-row keep working on the cards.
// Narrow windows and tablets below the md breakpoint (900 px) take the same
// layout: at 754 px a folder rail beside the table left it too cramped.
// From 900 px up the page is the table with the full toolbar.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import DevelopView from "../DevelopView";

const h = vi.hoisted(() => {
  // The real backend with stars, folders, Filter and Group by on; each case
  // turns what it needs off.
  const base = Object.freeze({
    real: true,
    listStars: true,
    listFolders: true,
    listFilters: true,
    listGroupBy: true,
    searchScope: "name",
  });
  return {
    noop: () => {},
    Null: () => null,
    request: vi.fn(),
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
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: h.request,
      post: h.request,
      delete: h.request,
    },
  };
});
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: h.noop,
  handleOnDocsClicked: h.noop,
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.Null,
}));
vi.mock("../hooks/useDatasetListQuery", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetListQuery: () => ({
    data: h.data,
    isLoading: false,
    isError: false,
    refetch: h.noop,
  }),
  queryErrorSentence: () => null,
}));
vi.mock("../organize/realFolderApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useRealFolderInventory: () => ({
    data: h.inventory,
    isError: false,
    refetch: h.noop,
  }),
}));
vi.mock("../hooks/useDatasetStars", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.noop,
}));
vi.mock("../hooks/useGroupCollapse", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => [new Set(), h.noop],
}));
vi.mock("../organize/useDatasetOrganize", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => ({ openFor: h.noop }),
}));
vi.mock("../organize/useFolderActions", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => ({ open: h.noop }),
}));
vi.mock("src/api/develop/dataset-org", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetStar: () => ({ mutateAsync: h.request }),
  errorSentence: () => "Unexpected error",
}));
vi.mock(
  "src/sections/common/ux/oneview/useColumnLayout",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => ({ visibleIds: ["name"] }),
  }),
);
vi.mock("src/sections/common/ux/oneview/ViewMenu", async (importOriginal) => ({
  ...(await importOriginal()),
  ViewMenu: h.Null,
}));
vi.mock("src/sections/common/ux/useShortcuts", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.noop,
  openShortcutSheet: h.noop,
}));
vi.mock(
  "src/sections/common/CommandPalette/commandRegistry",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useRegisterCommands: h.noop,
  }),
);
vi.mock("src/sections/common/ux/toast", async (importOriginal) => ({
  ...(await importOriginal()),
  notify: h.noop,
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
vi.mock("src/sections/common/export/ExportDialog", async (importOriginal) => ({
  ...(await importOriginal()),
  DatasetExportDialog: h.Null,
}));
vi.mock("../datasetListColumns", async (importOriginal) => ({
  ...(await importOriginal()),
  datasetListColumns: () => [],
}));
vi.mock("../organize/FolderBreadcrumb", () => ({ default: h.Null }));
vi.mock("../organize/FolderRail", () => ({
  default: () => <nav data-testid="folder-rail" aria-label="Folders" />,
}));

/* eslint-disable react/prop-types */
vi.mock("src/sections/common/ux/KeyHintTooltip", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ children }) => <>{children}</>,
}));
vi.mock("../organize/FolderDnd", async (importOriginal) => ({
  ...(await importOriginal()),
  FolderDndProvider: ({ children }) => <>{children}</>,
}));
// The grid itself is not under test.
vi.mock("src/components/data-table", async (importOriginal) => ({
  ...(await importOriginal()),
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

const HELLO = {
  id: "d-hello",
  name: "hello",
  numberOfDatapoints: 5,
  updated_at: "2024-01-02T03:04:05Z",
  latest_version: { number: 3, created_at: "2024-01-02T03:04:05Z" },
};
const PHONE = "(max-width:639.95px)";

const setWidth = (phone) => {
  window.matchMedia = (query) => ({
    matches: phone && query === PHONE,
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  });
};

// A viewport of `px` wide: each media query the page asks answers as a
// browser of that width would (max-width and min-width in px).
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
  h.data = { items: [HELLO], total: 1, folders: [] };
  h.inventory = { folders: [], all_count: 1, starred_count: 0 };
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
});

describe("Datasets list on a phone", () => {
  it("puts search on its own full-width row", () => {
    setWidth(true);
    mount();
    const search = screen.getByRole("textbox", { name: "Search datasets" });
    expect(search.closest(".MuiTextField-root")).toHaveStyle({ width: "100%" });
  });

  it("moves New folder into a More menu and keeps New dataset visible", () => {
    setWidth(true);
    h.caps = { ...h.base, listFolders: true };
    mount();
    expect(screen.getByRole("button", { name: "New dataset" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: "New folder" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    expect(
      within(screen.getByRole("menu")).getByRole("menuitem", {
        name: "New folder",
      }),
    ).toBeInTheDocument();
  });

  it("moves the Starred toggle into the More menu", () => {
    setWidth(true);
    h.caps = { ...h.base, listFolders: false };
    mount();
    expect(screen.queryByRole("button", { name: "Starred" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "More" }));
    expect(
      within(screen.getByRole("menu")).getByRole("menuitem", {
        name: "Starred",
      }),
    ).toBeInTheDocument();
  });

  it("shows each dataset as a card with name, rows, created and version", () => {
    setWidth(true);
    mount();
    expect(screen.queryByTestId("datasets-table")).toBeNull();
    const list = screen.getByRole("list", { name: "Datasets" });
    const card = within(list).getByRole("listitem");
    expect(within(card).getByText("hello")).toBeInTheDocument();
    expect(card).toHaveTextContent("5 rows");
    expect(card).toHaveTextContent("Created");
    expect(card).toHaveTextContent("v3");
  });

  it("opens the dataset when the card is clicked", () => {
    setWidth(true);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Open hello" }));
    expect(window.location.pathname).toBe("/dashboard/develop/d-hello");
  });

  it("selects a card, shows the selection bar and deletes from it", () => {
    setWidth(true);
    mount();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select hello" }));
    const bar = screen.getByRole("region", { name: "Selection actions" });
    fireEvent.click(within(bar).getByRole("button", { name: "Delete 1" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toHaveTextContent("hello");
  });
});

describe("Datasets list at 754 px, below the md breakpoint", () => {
  it("shows the cards and the compact toolbar, not a cramped table", () => {
    atWidth(754);
    h.caps = { ...h.base, listFolders: true };
    mount();
    expect(screen.queryByTestId("datasets-table")).toBeNull();
    const list = screen.getByRole("list", { name: "Datasets" });
    expect(within(list).getByText("hello")).toBeInTheDocument();
    const search = screen.getByRole("textbox", { name: "Search datasets" });
    expect(search.closest(".MuiTextField-root")).toHaveStyle({ width: "100%" });
    expect(screen.getByRole("button", { name: "More" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "New dataset" })).toBeEnabled();
  });

  it("loads with card placeholders and no count", () => {
    atWidth(754);
    h.data = null;
    mount();
    expect(screen.getByLabelText("Loading datasets")).toBeInTheDocument();
    expect(screen.getAllByTestId("card-skeleton").length).toBeGreaterThan(0);
    expect(screen.queryByTestId("list-skeleton-header")).toBeNull();
    expect(screen.getByTestId("datasets-list-count")).toHaveTextContent(/^$/);
  });
});

describe("Datasets list from 900 px up", () => {
  it("keeps the table and the full toolbar at 1440 px", () => {
    atWidth(1440);
    h.caps = { ...h.base, listFolders: true };
    mount();
    expect(screen.getByTestId("datasets-table")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Datasets" })).toBeNull();
    expect(screen.queryByRole("button", { name: "More" })).toBeNull();
    expect(screen.getByRole("button", { name: "New folder" })).toBeEnabled();
  });

  it("keeps the table and the full toolbar", () => {
    setWidth(false);
    h.caps = { ...h.base, listFolders: true };
    mount();
    expect(screen.getByTestId("datasets-table")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Datasets" })).toBeNull();
    expect(screen.queryByRole("button", { name: "More" })).toBeNull();
    expect(screen.getByRole("button", { name: "New folder" })).toBeEnabled();
    const search = screen.getByRole("textbox", { name: "Search datasets" });
    expect(search.closest(".MuiTextField-root")).toHaveStyle({
      width: "300px",
    });
  });
});
