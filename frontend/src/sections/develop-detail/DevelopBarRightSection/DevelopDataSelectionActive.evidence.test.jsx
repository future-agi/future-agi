import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import { useDevelopFilterStore, useDevelopSearchStore } from "../states";
import { useDataGridViewStore } from "../DataTab/DataGrid/useDataGridView";

const selection = vi.hoisted(() => ({ selectAll: false, toggledNodes: [] }));
const dialog = vi.hoisted(() => ({ props: null }));
const auth = vi.hoisted(() => ({ role: "Owner" }));
const axiosGet = vi.hoisted(() => vi.fn());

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
    },
  },
}));
vi.mock("../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    refreshGrid: vi.fn(),
    gridApi: { current: { getGridOption: () => ({ totalRowCount: 40 }) } },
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

const renderBar = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DevelopDataSelectionActive />
    </QueryClientProvider>,
  );

const action = () =>
  screen.getByRole("button", { name: "Create environment test" });

beforeEach(() => {
  selection.selectAll = false;
  selection.toggledNodes = ["r1", "r2"];
  dialog.props = null;
  auth.role = "Owner";
  axiosGet.mockReset();
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.setState({ search: "" });
  useDataGridViewStore.setState({ views: {} });
});

afterEach(() => {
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
});
