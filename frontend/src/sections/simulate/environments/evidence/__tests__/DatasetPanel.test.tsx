import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import type { MockInstance } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

const { default: axios } = await import("src/utils/axios");
const { default: DatasetPanel } = await import("../DatasetPanel");

const ENV = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "Support line",
};
const IMPORT = "22222222-2222-2222-2222-222222222222";
const IMPORTS_URL = `/simulate/api/harness-environments/${ENV.id}/evidence-imports/`;
const DATASETS_URL = "/model-hub/develops/get-datasets/";
const tableUrl = (id: string) => `/model-hub/develops/${id}/get-dataset-table/`;

interface Dataset {
  id: string;
  name: string;
  number_of_datapoints: number;
  source?: string;
  is_production?: boolean;
}

const fixture = vi.hoisted(() => ({
  datasets: [] as unknown[],
  columns: [] as unknown[],
  rows: [] as unknown[],
  name: "",
}));

const row = (id: string, text: string) => ({
  row_id: id,
  c1: { cell_value: text },
  c2: { cell_value: "Refunded" },
});

let get: MockInstance;
let post: MockInstance;

beforeEach(() => {
  fixture.datasets = [
    {
      id: "d1",
      name: "Support tickets",
      number_of_datapoints: 3,
      source: "build",
    },
    {
      id: "d2",
      name: "Prod calls",
      number_of_datapoints: 40,
      source: "observe",
      is_production: true,
    },
  ] satisfies Dataset[];
  fixture.columns = [
    { id: "c1", name: "message", data_type: "text" },
    { id: "c2", name: "resolution", data_type: "text" },
    { id: "c3", name: "recording", data_type: "audio" },
  ];
  fixture.rows = [
    row("r1", "Refund my order"),
    row("r2", "Change my address"),
    row("r3", "Cancel my plan"),
  ];
  fixture.name = "Support tickets";
  get = vi.spyOn(axios, "get").mockImplementation(async (url: string) => {
    if (url === DATASETS_URL)
      return { data: { result: { datasets: fixture.datasets } } };
    if (url.endsWith("/get-dataset-table/"))
      return {
        data: {
          result: {
            table: fixture.rows,
            column_config: fixture.columns,
            metadata: {
              total_rows: fixture.rows.length,
              dataset_name: fixture.name,
            },
          },
        },
      };
    throw new Error(`unexpected GET ${url}`);
  });
  post = vi
    .spyOn(axios, "post")
    .mockImplementation(async (url: string) =>
      url === IMPORTS_URL ? { data: { id: IMPORT, cases: [] } } : { data: {} },
    );
});

afterEach(() => {
  get.mockRestore();
  post.mockRestore();
});

const renderPanel = (preselected: unknown = null) => {
  const onCreated = vi.fn();
  const onSelectSource = vi.fn();
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      }
    >
      <DatasetPanel
        env={ENV}
        preselected={preselected as never}
        onCreated={onCreated}
        onSelectSource={onSelectSource}
        footer={document.body}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
  return { onCreated, onSelectSource };
};

const chooseDataset = async (name = "Support tickets") =>
  fireEvent.click(
    await screen.findByRole("button", { name: new RegExp(`^${name}`) }),
  );

const roleSelect = (column: string) =>
  screen.getByRole("combobox", { name: `What ${column} becomes` });

const setRole = async (column: string, label: string) => {
  fireEvent.mouseDown(roleSelect(column));
  fireEvent.click(await screen.findByRole("option", { name: label }));
};

describe("DatasetPanel", () => {
  it("lists datasets with their size and tag, production first-class", async () => {
    renderPanel();

    expect(
      await screen.findByRole("button", { name: /^Support tickets/ }),
    ).toHaveTextContent("3 rows · Created");
    expect(
      screen.getByRole("button", { name: /^Prod calls/ }),
    ).toHaveTextContent("40 rows · Production");
    expect(
      screen.getByText("Choose a dataset to see its rows."),
    ).toBeInTheDocument();
  });

  it("guesses roles from column names and never offers a media column", async () => {
    renderPanel();
    await chooseDataset();

    expect(
      await screen.findByRole("combobox", { name: "What message becomes" }),
    ).toHaveTextContent("Caller's request");
    expect(roleSelect("resolution")).toHaveTextContent("Expected outcome");
    expect(screen.queryByText("recording")).toBeNull();
  });

  it("creates nothing until a column is the Caller's request", async () => {
    renderPanel();
    await chooseDataset();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    );

    await setRole("message", "Ignore");

    expect(
      screen.getByText(
        "Set one column to Caller's request — it's what each scenario's caller asks for.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue with 1 row" }),
    ).toBeDisabled();

    await setRole("resolution", "Caller's request");
    // A role held once is taken: the other column cannot hold it too.
    fireEvent.mouseDown(roleSelect("message"));
    expect(
      await screen.findByRole("option", { name: "Caller's request" }),
    ).toHaveAttribute("aria-disabled", "true");
    fireEvent.keyDown(screen.getByRole("listbox"), { key: "Escape" });
    expect(
      screen.getByRole("button", { name: "Continue with 1 row" }),
    ).toBeEnabled();
    expect(post).not.toHaveBeenCalled();
  });

  it("sends Select all as selected_all_rows, with the rows left out", async () => {
    const { onCreated } = renderPanel();
    await chooseDataset();
    fireEvent.click(
      await screen.findByRole("button", { name: "Select all 3" }),
    );
    fireEvent.click(screen.getByRole("checkbox", { name: "Pick row 2" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 2 rows" }),
    );

    expect(
      await screen.findByText("2 rows from Support tickets"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create 2 drafts" }));

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post.mock.calls[0][1]).toMatchObject({
      source_kind: "dataset",
      dataset_id: "d1",
      ids: ["r2"],
      selected_all_rows: true,
      columns: { roles: { c1: "request", c2: "expected" } },
    });
    expect(post.mock.calls[0][1]).not.toHaveProperty("goal");
    expect(post.mock.calls[0][1]).not.toHaveProperty("production");
  });

  it("says a production dataset's rows become regression tests", async () => {
    fixture.name = "Prod calls";
    renderPanel();
    await chooseDataset("Prod calls");
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 row" }),
    );

    expect(
      await screen.findByText(
        "From production — these become regression tests",
      ),
    ).toBeInTheDocument();
  });

  it("opens on a handed-over dataset with its rows ticked, even off the list's first page", async () => {
    fixture.datasets = [];
    fixture.name = "Older dataset";
    renderPanel({
      datasetId: "d9",
      rowIds: ["r1", "r3"],
      selectedAllRows: false,
    });

    expect(await screen.findByText("Older dataset")).toBeInTheDocument();
    expect(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    ).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Pick row 2" }),
    ).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Pick row 3" })).toBeChecked();
    expect(get).toHaveBeenCalledWith(tableUrl("d9"), expect.anything());
  });

  it("goes back to the picks, with them kept, from Draft settings", async () => {
    renderPanel();
    await chooseDataset();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 row" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Change selection" }),
    );

    expect(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    ).toBeChecked();
  });

  it("keeps the dataset list beside the rows, and another dataset starts afresh", async () => {
    renderPanel();
    await chooseDataset();
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    );
    await setRole("message", "Ignore");

    // The list stays, the chosen one pressed, with no Change link to find.
    expect(screen.getByLabelText("Search datasets")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /^Support tickets/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("button", { name: /^Change/ })).toBeNull();

    // Choosing the one already open keeps its picks and roles.
    await chooseDataset();
    expect(screen.getByRole("checkbox", { name: "Pick row 1" })).toBeChecked();
    expect(roleSelect("message")).toHaveTextContent("Ignore");

    fixture.name = "Prod calls";
    await chooseDataset("Prod calls");

    expect(screen.getByRole("button", { name: /^Prod calls/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      screen.getByRole("button", { name: /^Support tickets/ }),
    ).toHaveAttribute("aria-pressed", "false");
    // Same row ids in both fixtures: row 1 unticked means the picks reset.
    expect(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    ).not.toBeChecked();
    expect(
      await screen.findByRole("combobox", { name: "What message becomes" }),
    ).toHaveTextContent("Caller's request");
    expect(get).toHaveBeenCalledWith(tableUrl("d2"), expect.anything());
  });

  it("fades the table's right edge while columns lie past it", async () => {
    const width = vi
      .spyOn(HTMLElement.prototype, "scrollWidth", "get")
      .mockReturnValue(900);
    const shown = vi
      .spyOn(HTMLElement.prototype, "clientWidth", "get")
      .mockReturnValue(400);
    try {
      renderPanel();
      await chooseDataset();
      const table = (
        await screen.findByRole("checkbox", { name: "Pick row 1" })
      ).closest("[data-fade-end]") as HTMLElement;

      expect(table).toHaveAttribute("data-fade-end", "true");
      table.scrollLeft = 500;
      fireEvent.scroll(table);
      expect(table).toHaveAttribute("data-fade-end", "false");
    } finally {
      width.mockRestore();
      shown.mockRestore();
    }
  });

  it("refuses more rows than one import takes", async () => {
    fixture.datasets = [
      { id: "d1", name: "Support tickets", number_of_datapoints: 2001 },
    ];
    renderPanel();
    await chooseDataset();
    fireEvent.click(
      await screen.findByRole("button", { name: "Select all 2,001" }),
    );

    expect(
      screen.getByText(
        "An import takes up to 2,000 rows. Pick fewer, or search to narrow them.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue with 2,001 rows" }),
    ).toBeDisabled();
  });

  it("offers an upload, in the drawer, when the workspace has no dataset", async () => {
    fixture.datasets = [];
    const { onSelectSource } = renderPanel();

    const empty = (
      await screen.findByText("No datasets in this workspace yet.")
    ).parentElement as HTMLElement;
    fireEvent.click(
      within(empty.parentElement as HTMLElement).getByRole("button", {
        name: "Upload a CSV or JSON",
      }),
    );

    expect(onSelectSource).toHaveBeenCalledWith("files", { mode: "file" });
  });
});
