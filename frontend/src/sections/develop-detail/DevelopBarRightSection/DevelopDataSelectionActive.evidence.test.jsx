import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import { useDevelopFilterStore, useDevelopSearchStore } from "../states";
import { useDataGridViewStore } from "../DataTab/DataGrid/useDataGridView";
import { useAsOfViewStore } from "../DataTab/Versions/versionedSource";

const selection = vi.hoisted(() => ({ selectAll: false, toggledNodes: [] }));
const dialog = vi.hoisted(() => ({ props: null }));
const auth = vi.hoisted(() => ({ role: "Owner" }));
const axiosGet = vi.hoisted(() => vi.fn());
const snack = vi.hoisted(() => vi.fn());
// The version routes, for the tests that read versions.
const routes = vi.hoisted(() => ({ versions: undefined }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "d1" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => axiosGet(...args), post: vi.fn(), delete: vi.fn() },
  endpoints: {
    develop: {
      getDatasetDetail: (id) => `/model-hub/develops/${id}/table/`,
      get versions() {
        return routes.versions;
      },
    },
  },
}));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => snack(...args),
}));
// The grid's context as its last read left it (getRows).
const grid = vi.hoisted(() => ({ context: null }));
vi.mock("../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: vi.fn(),
    gridApi: { current: { getGridOption: () => grid.context } },
  }),
}));
vi.mock("../states", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopSelectedRowsStoreShallow: (pick) =>
    pick({ ...selection, resetSelectedRows: vi.fn() }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: auth.role }),
}));
vi.mock("../DataTab/DataMenuList/DataMenuList", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/simulate/environments/evidence/CreateEnvironmentTestDialog",
  () => ({
    default: (props) => {
      dialog.props = props;
      return <div data-testid="create-environment-test" />;
    },
  }),
);

const { default: DevelopDataSelectionActive } = await import(
  "./DevelopDataSelectionActive"
);
const { describeShownRows } = await import("../DataTab/DataGrid/shownRows");

const renderBar = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DevelopDataSelectionActive />
    </QueryClientProvider>,
  );

/** The grid has read the rows it shows now: `total`, `saved` of them saved. */
const gridRead = (total, saved = total) => {
  grid.context = {
    totalRowCount: total,
    filteredRowCount: saved,
    shownKey: describeShownRows("d1").key,
  };
};

const action = () =>
  screen.getByRole("button", { name: "Create environment test" });

beforeEach(() => {
  selection.selectAll = false;
  selection.toggledNodes = ["r1", "r2"];
  dialog.props = null;
  auth.role = "Owner";
  axiosGet.mockReset();
  snack.mockReset();
  routes.versions = undefined;
  useAsOfViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.setState({ search: "" });
  useDataGridViewStore.setState({ views: {} });
  gridRead(40);
});

afterEach(() => {
  useAsOfViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.setState({ search: "" });
  useDataGridViewStore.setState({ views: {} });
});

describe("DevelopDataSelectionActive: Create environment test", () => {
  it("opens the environment picker for the picked rows of this dataset", async () => {
    renderBar();

    await userEvent.click(action());

    expect(screen.getByTestId("create-environment-test")).toBeInTheDocument();
    expect(dialog.props).toMatchObject({
      datasetId: "d1",
      sourceKind: "dataset",
      ids: ["r1", "r2"],
      selectedAllRows: false,
    });
  });

  it("hands over Select all, with the rows left out", async () => {
    selection.selectAll = true;
    selection.toggledNodes = ["r7"];
    renderBar();

    await userEvent.click(action());

    expect(dialog.props).toMatchObject({ ids: ["r7"], selectedAllRows: true });
  });

  it("takes more than 20 rows: the drawer applies the import's limit", () => {
    selection.toggledNodes = Array.from({ length: 21 }, (_, n) => `r${n}`);
    renderBar();

    expect(action()).toBeEnabled();
  });

  it("is off for someone who may not edit the dataset", () => {
    auth.role = "Viewer";
    renderBar();

    expect(action()).toBeDisabled();
  });

  it("resolves only the filtered matching row IDs when Select all is active under a filter", async () => {
    selection.selectAll = true;
    selection.toggledNodes = ["r2"];
    useDataGridViewStore.getState().patch("d1", { failedOnly: true });
    gridRead(3);
    axiosGet.mockResolvedValueOnce({
      data: {
        result: {
          table: [{ row_id: "r1" }, { row_id: "r2" }, { row_id: "r3" }],
          metadata: { has_more: false },
        },
      },
    });
    renderBar();

    await userEvent.click(action());

    expect(
      await screen.findByTestId("create-environment-test"),
    ).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(axiosGet).toHaveBeenCalledWith(
      "/model-hub/develops/d1/table/",
      expect.objectContaining({
        params: expect.objectContaining({
          filters: expect.stringContaining("system:row_failed"),
        }),
      }),
    );
    expect(dialog.props).toMatchObject({
      datasetId: "d1",
      sourceKind: "dataset",
      ids: ["r1", "r3"],
      selectedAllRows: false,
    });
  });

  it("resolves only matching row IDs when Select all is active under search", async () => {
    selection.selectAll = true;
    selection.toggledNodes = [];
    useDevelopSearchStore.setState({ search: "needle" });
    gridRead(2);
    axiosGet.mockResolvedValueOnce({
      data: {
        result: {
          table: [{ row_id: "m1" }, { row_id: "m2" }],
          metadata: { has_more: false },
        },
      },
    });
    renderBar();

    await userEvent.click(action());

    expect(
      await screen.findByTestId("create-environment-test"),
    ).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledWith(
      "/model-hub/develops/d1/table/",
      expect.objectContaining({
        params: expect.objectContaining({
          search: expect.stringContaining("needle"),
        }),
      }),
    );
    expect(dialog.props).toMatchObject({
      datasetId: "d1",
      sourceKind: "dataset",
      ids: ["m1", "m2"],
      selectedAllRows: false,
    });
  });

  it("resolves only the added rows when Select all is active under Rows added after v1", async () => {
    selection.selectAll = true;
    selection.toggledNodes = ["a2"];
    routes.versions = {
      list: (id) => `/model-hub/datasets/${id}/versions/`,
      table: (id, version) =>
        `/model-hub/datasets/${id}/versions/${version}/table/`,
    };
    useAsOfViewStore.getState().setView("d1", { addedSince: 1 });
    gridRead(3);
    axiosGet.mockImplementation(async (url) =>
      url === "/model-hub/datasets/d1/versions/"
        ? {
            data: {
              result: {
                versions: [
                  { id: "id-2", number: 2, is_latest: true },
                  { id: "id-1", number: 1 },
                ],
                offset: 0,
                limit: 100,
                has_more: false,
              },
            },
          }
        : {
            data: {
              result: {
                table: [{ row_id: "a1" }, { row_id: "a2" }, { row_id: "a3" }],
                metadata: { has_more: false },
              },
            },
          },
    );
    renderBar();

    await userEvent.click(action());

    expect(
      await screen.findByTestId("create-environment-test"),
    ).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledWith(
      "/model-hub/datasets/d1/versions/id-1/table/",
      expect.objectContaining({
        params: expect.objectContaining({ compare: "since", change: "added" }),
      }),
    );
    expect(axiosGet).not.toHaveBeenCalledWith(
      "/model-hub/develops/d1/table/",
      expect.anything(),
    );
    expect(dialog.props).toMatchObject({
      ids: ["a1", "a3"],
      selectedAllRows: false,
    });
  });

  it("leaves unsaved rows out of a picked selection", async () => {
    selection.toggledNodes = ["r1", "new-1", "imp-2"];
    renderBar();

    await userEvent.click(action());

    expect(dialog.props).toMatchObject({ ids: ["r1"], selectedAllRows: false });
  });

  it("leaves unsaved rows out of the Select all exclusions", async () => {
    selection.selectAll = true;
    selection.toggledNodes = ["r7", "new-1"];
    renderBar();

    await userEvent.click(action());

    expect(dialog.props).toMatchObject({ ids: ["r7"], selectedAllRows: true });
  });

  it.each([
    ["only unsaved rows are picked", false, ["new-1", "imp-2"]],
    ["Select all leaves out every saved row", true, ["r1", "r2"]],
  ])("says so instead of opening when %s", async (_label, all, toggled) => {
    selection.selectAll = all;
    selection.toggledNodes = toggled;
    // Two saved rows and two unsaved ones.
    gridRead(4, 2);
    renderBar();

    await userEvent.click(action());

    expect(snack).toHaveBeenCalledWith(
      "None of the selected rows is in the saved version.",
      { variant: "info" },
    );
    expect(
      screen.queryByTestId("create-environment-test"),
    ).not.toBeInTheDocument();
  });
});
