// The dataset page's one way to an expression filter: Filter, its Expression
// tab, then the dialog. The panel, the tab and the dialog are the real ones;
// only the reads are answered here, in the server's shape.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { useDevelopFilterStore } from "../../../states";
import {
  getDataGridFilters,
  getDataGridView,
  useDataGridViewStore,
} from "../../DataGrid/useDataGridView";

const DATASET = "dataset-expression-tab";
const UNITS = "0f0c2f3e-5a53-4d47-9c39-3a7f0f6d1a01";

vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetColumnConfig: () => [
    {
      field: UNITS,
      headerName: "units",
      col: { id: UNITS, name: "units", data_type: "integer" },
    },
  ],
  useGetJsonColumnSchema: () => ({ data: undefined }),
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ dataset: DATASET }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));
vi.mock("src/api/develop/row-collab", () => ({
  useAssignments: () => ({ data: undefined }),
  useTranslateInfo: () => ({ data: undefined }),
}));
vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));

import TraceFilterPanel from "src/sections/projects/LLMTracing/TraceFilterPanel";
import DevelopFilterBox from "../DevelopFilterBox";

const row = (id, units) => ({
  row_id: id,
  [UNITS]: { cell_value: String(units), status: "pass", metadata: {} },
});

// get-dataset-table: three rows, of which one matches the expression.
const tableAnswer = (url, { params } = {}) => {
  const filtered = String(params?.filters).includes("system:expression");
  return Promise.resolve({
    data: {
      result: {
        metadata: { total_rows: filtered ? 1 : 3, total_pages: 1 },
        column_config: [
          {
            id: UNITS,
            name: "units",
            data_type: "integer",
            origin_type: "others",
            source_id: null,
            status: "Completed",
            is_visible: true,
            // A column nobody gave a role.
            role: null,
          },
        ],
        table: [row("r1", 1), row("r2", 2), row("r3", 90)],
      },
    },
  });
};

const openFilter = () =>
  act(async () => {
    useDevelopFilterStore.getState().setDevelopFilterOpen(true);
  });
const tab = (name) => screen.queryByRole("tab", { name });

let get;
beforeEach(() => {
  get = vi.spyOn(axios, "get").mockImplementation(tableAnswer);
});

afterEach(() => {
  cleanup();
  get.mockRestore();
  useDevelopFilterStore.getState().setDevelopFilterOpen(false);
  useDevelopFilterStore.getState().resetFilters();
  useDataGridViewStore.setState({ views: {} });
});

describe("expression filter on the dataset page", () => {
  it("is written from the Filter panel and becomes the grid's filter", async () => {
    render(<DevelopFilterBox />);
    await openFilter();
    expect(tab("Basic")).toHaveAttribute("aria-selected", "true");

    fireEvent.click(tab("Expression"));
    fireEvent.click(
      screen.getByRole("button", { name: "Write an expression" }),
    );

    const input = await screen.findByRole("textbox", { name: "Expression" });
    // The filter panel gives way to the dialog.
    expect(useDevelopFilterStore.getState().isDevelopFilterOpen).toBe(false);
    fireEvent.change(input, { target: { value: "units > 50" } });
    await waitFor(() =>
      expect(screen.getByText("Matches 1 of 3 rows")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Apply filter" }));

    expect(getDataGridView(DATASET).expression).toBe("units > 50");
    expect(getDataGridFilters(DATASET)).toEqual([
      {
        column_id: "system:expression",
        filter_config: {
          filter_type: "text",
          filter_op: "equals",
          filter_value: "units > 50",
        },
      },
    ]);
  });

  it("opens on the expression that is set, which can be removed there", async () => {
    useDataGridViewStore.getState().patch(DATASET, {
      expression: "units > 50",
    });
    render(<DevelopFilterBox />);
    await openFilter();

    expect(tab("Expression")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("units > 50")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Remove expression" }));

    expect(getDataGridView(DATASET).expression).toBeFalsy();
    expect(getDataGridFilters(DATASET)).toEqual([]);
    // Basic stays one click away from an expression.
    fireEvent.click(tab("Basic"));
    expect(
      screen.getByRole("button", { name: "Add filter" }),
    ).toBeInTheDocument();
  });

  it("is not offered by a panel whose page has no expression filter", async () => {
    render(
      <TraceFilterPanel
        anchorEl={document.body}
        open
        onClose={vi.fn()}
        onApply={vi.fn()}
        properties={[]}
        source="dataset"
        projectId={DATASET}
        showAi={false}
        initialTab="expression"
      />,
    );
    expect(tab("Expression")).toBeNull();
    expect(tab("Basic")).toHaveAttribute("aria-selected", "true");
    expect(
      screen.getByRole("button", { name: "Add filter" }),
    ).toBeInTheDocument();
  });
});
