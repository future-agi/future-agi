import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import type { MockInstance } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));

const { default: axios } = await import("src/utils/axios");
const { default: DatasetPanel } = await import("../DatasetPanel");
const { importedSourcesKey } = await import(
  "src/api/simulate-environments/evidenceImports"
);
const { importedDatasetRowsKey } = await import(
  "src/api/simulate-environments/evidenceSources"
);

const ENV = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "Support line",
};
const IMPORT = "22222222-2222-2222-2222-222222222222";
const IMPORTS_URL = `/simulate/api/harness-environments/${ENV.id}/evidence-imports/`;
const IMPORTED_URL = `/simulate/api/harness-environments/${ENV.id}/evidence-sources/imported/`;
const DATASETS_URL = "/model-hub/develops/get-datasets/";
const tableUrl = (id: string) => `/model-hub/develops/${id}/get-dataset-table/`;

interface Dataset {
  id: string;
  name: string;
  number_of_datapoints: number;
  source?: string;
}

const fixture = vi.hoisted(() => ({
  datasets: [] as unknown[],
  columns: [] as unknown[],
  rows: [] as unknown[],
  name: "",
  // The rows of d1 this environment already added or drafted, and whether
  // more were left out of that answer.
  held: {} as Record<string, "added" | "drafted">,
  truncated: false,
}));

const row = (id: string, text: string) => ({
  row_id: id,
  c1: { cell_value: text },
  c2: { cell_value: "Refunded" },
});

// The panel's reads: the datasets, a dataset's rows, and the rows of d1 this
// environment holds, asked by dataset_id and nothing else.
const answerGet = async (
  url: string,
  config?: { params?: Record<string, unknown> },
) => {
  if (url === DATASETS_URL)
    return { data: { result: { datasets: fixture.datasets } } };
  if (url === IMPORTED_URL) {
    const params = config?.params ?? {};
    if (Object.keys(params).join() !== "dataset_id")
      throw new Error(`unexpected params ${JSON.stringify(params)}`);
    const d1 = params.dataset_id === "d1";
    return {
      data: {
        statuses: d1 ? fixture.held : {},
        truncated: d1 && fixture.truncated,
        limit: 2000,
      },
    };
  }
  if (url.endsWith("/get-dataset-table/")) {
    // Paged as the server pages it: reading every match takes page after page.
    const size = Number(config?.params?.page_size ?? fixture.rows.length);
    const start = Number(config?.params?.current_page_index ?? 0) * size;
    return {
      data: {
        result: {
          table: fixture.rows.slice(start, start + size),
          column_config: fixture.columns,
          metadata: {
            total_rows: fixture.rows.length,
            dataset_name: fixture.name,
            has_more: start + size < fixture.rows.length,
          },
        },
      },
    };
  }
  throw new Error(`unexpected GET ${url}`);
};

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
  fixture.held = {};
  fixture.truncated = false;
  get = vi.spyOn(axios, "get").mockImplementation(answerGet);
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
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  render(
    <QueryClientProvider client={client}>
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
  return { onCreated, onSelectSource, client };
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

// Select all and Continue wait for the read of the rows already added or
// drafted here, which may answer after the rows show.
const whenEnabled = async (name: string) => {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  return button;
};

describe("DatasetPanel", () => {
  it("lists datasets with their size and where they came from", async () => {
    renderPanel();

    expect(
      await screen.findByRole("button", { name: /^Support tickets/ }),
    ).toHaveTextContent("3 rows · Created");
    expect(
      screen.getByRole("button", { name: /^Prod calls/ }),
    ).toHaveTextContent("40 rows · From Observe");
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
    fireEvent.click(await whenEnabled("Select all 3"));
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
      production: false,
    });
    expect(post.mock.calls[0][1]).not.toHaveProperty("goal");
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
    fireEvent.click(await whenEnabled("Continue with 1 row"));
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
    fireEvent.click(await whenEnabled("Select all 2,001"));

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

  describe("rows this environment already added or drafted", () => {
    const pickRow = (n: number) =>
      screen.getByRole("checkbox", { name: `Pick row ${n}` });
    const rowOf = (n: number) => pickRow(n).closest("tr") as HTMLElement;

    it("badges them as the Observe picker does, and they can't be picked", async () => {
      fixture.held = { r1: "added", r3: "drafted" };
      renderPanel();
      await chooseDataset();

      expect(await screen.findByText("Already added")).toBeInTheDocument();
      expect(within(rowOf(1)).getByText("Already added")).toBeInTheDocument();
      expect(within(rowOf(3)).getByText("Drafted")).toBeInTheDocument();
      expect(within(rowOf(2)).queryByText(/Already added|Drafted/)).toBeNull();
      expect(pickRow(1)).toBeDisabled();
      expect(pickRow(3)).toBeDisabled();
      expect(pickRow(2)).toBeEnabled();
      expect(get).toHaveBeenCalledWith(
        IMPORTED_URL,
        expect.objectContaining({ params: { dataset_id: "d1" } }),
      );
    });

    it("names their column, and each one's checkbox says why it's off", async () => {
      fixture.held = { r1: "added", r3: "drafted" };
      renderPanel();
      await chooseDataset();
      await screen.findByText("Already added");

      expect(
        screen.getByRole("columnheader", { name: "In this environment" }),
      ).toBeInTheDocument();
      expect(pickRow(1)).toHaveAccessibleDescription("Already added");
      expect(pickRow(3)).toHaveAccessibleDescription("Drafted");
      expect(pickRow(2)).not.toHaveAttribute("aria-describedby");
    });

    it("leaves them out of Select all: the import lists them with the rows left out", async () => {
      fixture.held = { r1: "added" };
      const { onCreated } = renderPanel();
      await chooseDataset();
      await screen.findByText("Already added");

      fireEvent.click(screen.getByRole("button", { name: "Select all 3" }));
      expect(pickRow(1)).not.toBeChecked();
      expect(pickRow(3)).toBeChecked();
      fireEvent.click(pickRow(2));
      fireEvent.click(
        screen.getByRole("button", { name: "Continue with 1 row" }),
      );
      fireEvent.click(
        await screen.findByRole("button", { name: "Create 1 draft" }),
      );

      await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
      const body = post.mock.calls[0][1];
      expect(body).toMatchObject({ dataset_id: "d1", selected_all_rows: true });
      expect([...body.ids].sort()).toEqual(["r1", "r2"]);
    });

    it("leaves them out of Select all while searching", async () => {
      fixture.held = { r3: "drafted" };
      const { onCreated } = renderPanel();
      await chooseDataset();
      await screen.findByText("Drafted");

      fireEvent.change(screen.getByLabelText("Search rows"), {
        target: { value: "my" },
      });
      expect(await screen.findByText("3 of 3 rows match")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Select all 3" }));
      fireEvent.click(
        await screen.findByRole("button", { name: "Continue with 2 rows" }),
      );
      fireEvent.click(
        await screen.findByRole("button", { name: "Create 2 drafts" }),
      );

      await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
      const body = post.mock.calls[0][1];
      expect(body).toMatchObject({ selected_all_rows: false });
      expect([...body.ids].sort()).toEqual(["r1", "r2"]);
    });

    it("drops one handed over from the Datasets page from the picks", async () => {
      fixture.held = { r1: "drafted" };
      renderPanel({
        datasetId: "d1",
        rowIds: ["r1", "r2"],
        selectedAllRows: false,
      });

      expect(await screen.findByText("Drafted")).toBeInTheDocument();
      expect(pickRow(1)).not.toBeChecked();
      expect(pickRow(1)).toBeDisabled();
      expect(pickRow(2)).toBeChecked();
      expect(
        screen.getByRole("button", { name: "Continue with 1 row" }),
      ).toBeEnabled();
    });

    it("still says too many when, searching, more rows match than one import takes besides the held ones", async () => {
      fixture.datasets = [
        { id: "d1", name: "Support tickets", number_of_datapoints: 2002 },
      ];
      fixture.rows = Array.from({ length: 2002 }, (_, i) =>
        row(`r${i + 1}`, `Ask ${i + 1}`),
      );
      fixture.held = { r1: "drafted" };
      renderPanel();
      await chooseDataset();
      await screen.findByText("Drafted");

      fireEvent.change(screen.getByLabelText("Search rows"), {
        target: { value: "Ask" },
      });
      expect(
        await screen.findByText("2,002 of 2,002 rows match"),
      ).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Select all 2,002" }));

      // 2,002 match and one is held: 2,001 left, one more than an import takes.
      expect(
        await screen.findByRole("button", { name: "Continue with 2,001 rows" }),
      ).toBeDisabled();
      expect(
        screen.getByText(
          "An import takes up to 2,000 rows. Pick fewer, or search to narrow them.",
        ),
      ).toBeInTheDocument();
    });

    it("refuses a Select all that leaves out more rows than one import takes, held ones counted", async () => {
      fixture.datasets = [
        { id: "d1", name: "Support tickets", number_of_datapoints: 3000 },
      ];
      // Held rows past the first page: Select all leaves each one out.
      const held: Record<string, "drafted"> = {};
      for (let n = 1; n <= 2000; n += 1) held[`h${n}`] = "drafted";
      fixture.held = held;
      renderPanel();
      await chooseDataset();
      fireEvent.click(await whenEnabled("Select all 3,000"));
      expect(
        await screen.findByRole("button", { name: "Continue with 1,000 rows" }),
      ).toBeEnabled();

      fireEvent.click(pickRow(2));

      expect(
        screen.getByRole("button", { name: "Continue with 999 rows" }),
      ).toBeDisabled();
      expect(
        screen.getByText(
          "An import can leave out up to 2,000 rows, counting the ones already added or drafted. Search to narrow them instead.",
        ),
      ).toBeInTheDocument();
    });

    it("keeps the rows sent once its own import holds them, so Retry still drafts them", async () => {
      post.mockImplementation(async (url: string) => {
        if (url === IMPORTS_URL) {
          // Created: its own row now reads as drafted here.
          fixture.held = { r1: "drafted" };
          return { data: { id: IMPORT, cases: [] } };
        }
        if (url === `${IMPORTS_URL}${IMPORT}/draft/`) throw new Error("busy");
        return { data: {} };
      });
      const { client } = renderPanel();
      await chooseDataset();
      fireEvent.click(
        await screen.findByRole("checkbox", { name: "Pick row 1" }),
      );
      fireEvent.click(await whenEnabled("Continue with 1 row"));
      fireEvent.click(
        await screen.findByRole("button", { name: "Create 1 draft" }),
      );

      expect(
        await screen.findByText(/drafting didn't start/),
      ).toBeInTheDocument();
      await waitFor(() =>
        expect(
          client.getQueryData(importedDatasetRowsKey(ENV.id, "d1")),
        ).toMatchObject({ statuses: { r1: "drafted" } }),
      );
      // Let the panel render that answer before reading it.
      await act(async () => {
        await new Promise((done) => setTimeout(done, 0));
      });

      expect(
        screen.getByText("1 row from Support tickets"),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    });

    it("sends nothing until they are read", async () => {
      let answer!: () => void;
      get.mockImplementation(
        async (url: string, config?: { params?: Record<string, unknown> }) => {
          if (url === IMPORTED_URL)
            await new Promise<void>((done) => {
              answer = () => done();
            });
          return answerGet(url, config);
        },
      );
      renderPanel();
      await chooseDataset();
      fireEvent.click(
        await screen.findByRole("checkbox", { name: "Pick row 1" }),
      );
      await waitFor(() =>
        expect(get).toHaveBeenCalledWith(IMPORTED_URL, expect.anything()),
      );

      expect(
        screen.getByRole("button", { name: "Continue with 1 row" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Select all 3" }),
      ).toBeDisabled();

      await act(async () => answer());

      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Continue with 1 row" }),
        ).toBeEnabled(),
      );
      expect(
        screen.getByRole("button", { name: "Select all 3" }),
      ).toBeEnabled();
    });

    it("says when they can't be read, sends nothing, and reads them again on Retry", async () => {
      fixture.held = { r1: "added" };
      let fail = true;
      get.mockImplementation(
        async (url: string, config?: { params?: Record<string, unknown> }) => {
          if (url === IMPORTED_URL && fail) throw new Error("busy");
          return answerGet(url, config);
        },
      );
      renderPanel();
      await chooseDataset();

      const warning = await screen.findByText(
        "Couldn't check which rows are already added or drafted here.",
      );
      fireEvent.click(
        await screen.findByRole("checkbox", { name: "Pick row 2" }),
      );
      expect(
        screen.getByRole("button", { name: "Continue with 1 row" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Select all 3" }),
      ).toBeDisabled();
      // Unread, so row 1 isn't marked yet.
      expect(screen.queryByText("Already added")).toBeNull();

      fail = false;
      const alert = warning.closest('[role="alert"]') as HTMLElement;
      fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));

      expect(await screen.findByText("Already added")).toBeInTheDocument();
      expect(pickRow(1)).toBeDisabled();
      expect(
        screen.queryByText(
          "Couldn't check which rows are already added or drafted here.",
        ),
      ).toBeNull();
      expect(
        screen.getByRole("button", { name: "Continue with 1 row" }),
      ).toBeEnabled();
    });

    it("refuses every row at once when more are held than the answer marks", async () => {
      fixture.held = { r1: "drafted" };
      fixture.truncated = true;
      // The upload hands its dataset over with every row picked.
      renderPanel({ datasetId: "d1", rowIds: [], selectedAllRows: true });

      expect(
        await screen.findByText(
          "Not all the rows already added or drafted here are marked: there are too many to show. You can't select every row at once, and rows you pick one by one may include some already here.",
        ),
      ).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Continue with 2 rows" }),
      ).toBeDisabled();

      fireEvent.click(screen.getByRole("button", { name: "Clear" }));
      expect(
        screen.getByRole("button", { name: "Select all 3" }),
      ).toBeDisabled();

      // Rows picked one by one still go.
      fireEvent.click(pickRow(2));
      expect(
        screen.getByRole("button", { name: "Continue with 1 row" }),
      ).toBeEnabled();

      // A search's Select all stays off too: its matches past the marked
      // rows may be held.
      fireEvent.change(screen.getByLabelText("Search rows"), {
        target: { value: "my" },
      });
      // One row is picked, so the count line also says so.
      expect(await screen.findByText(/3 of 3 rows match/)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: "Select all 3" }),
      ).toBeDisabled();
    });

    it("still refuses a search's Select all that left matches unread once more of its picks read as held", async () => {
      fixture.datasets = [
        { id: "d1", name: "Support tickets", number_of_datapoints: 2003 },
      ];
      fixture.rows = Array.from({ length: 2003 }, (_, i) =>
        row(`r${i + 1}`, `Ask ${i + 1}`),
      );
      const { client } = renderPanel();
      await chooseDataset();
      fireEvent.change(await screen.findByLabelText("Search rows"), {
        target: { value: "Ask" },
      });
      expect(
        await screen.findByText("2,003 of 2,003 rows match"),
      ).toBeInTheDocument();
      fireEvent.click(await whenEnabled("Select all 2,003"));
      expect(
        await screen.findByRole("button", {
          name: /^Continue with 2,00\d rows$/,
        }),
      ).toBeDisabled();

      // Two of the picked rows are drafted meanwhile: the picks drop them, and
      // the matches never read still don't fit one import.
      fixture.held = { r1: "drafted", r2: "drafted" };
      await act(async () => {
        await client.invalidateQueries({
          queryKey: importedSourcesKey(ENV.id),
        });
      });
      await waitFor(() =>
        expect(screen.getAllByText("Drafted")).toHaveLength(2),
      );

      expect(
        screen.getByRole("button", { name: /^Continue with/ }),
      ).toBeDisabled();
      expect(
        screen.getByText(
          "More rows match than an import takes (up to 2,000). Clear the selection, then search to narrow them.",
        ),
      ).toBeInTheDocument();
    });
  });
});
