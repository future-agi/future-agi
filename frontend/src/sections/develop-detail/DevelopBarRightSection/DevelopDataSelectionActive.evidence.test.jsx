import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

const selection = vi.hoisted(() => ({ selectAll: false, toggledNodes: [] }));
const dialog = vi.hoisted(() => ({ props: null }));
const auth = vi.hoisted(() => ({ role: "Owner" }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "d1" }),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  endpoints: { develop: {} },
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

const action = () =>
  screen.getByRole("button", { name: "Create environment test" });

beforeEach(() => {
  selection.selectAll = false;
  selection.toggledNodes = ["r1", "r2"];
  dialog.props = null;
  auth.role = "Owner";
  grid.context = {
    totalRowCount: 40,
    filteredRowCount: 40,
    shownKey: describeShownRows("d1").key,
  };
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
});
