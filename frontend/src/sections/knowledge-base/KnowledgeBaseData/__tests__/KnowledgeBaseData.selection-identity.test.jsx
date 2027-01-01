import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import KnowledgeBaseData from "../KnowledgeBaseData";

const transport = vi.hoisted(() => ({ get: vi.fn(), delete: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: transport,
  endpoints: {
    knowledge: {
      list: "/test/knowledge/list",
      knowledgeBase: "/test/knowledge",
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/knowledge-base/readiness", () => ({
  useRetryKnowledgeBaseFiles: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/sections/projects/UsersView/common", () => ({
  formatNumberWithCommas: (value) => String(value),
}));

/* eslint-disable react/prop-types */
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("../CellRenderer", () => ({ ProcessingStatusCell: () => null }));
vi.mock("../../UseInEnvironmentDialog", () => ({ default: () => null }));

vi.mock("@mui/x-data-grid", () => {
  function DataGrid({
    rows,
    getRowId,
    rowSelectionModel,
    onRowSelectionModelChange,
  }) {
    return (
      <div>
        {rows.map((row) => {
          const id = getRowId ? getRowId(row) : row.id;
          return (
            <label key={id}>
              <input
                type="checkbox"
                aria-label={row.name}
                checked={rowSelectionModel.includes(id)}
                onChange={(event) => {
                  onRowSelectionModelChange(
                    event.target.checked
                      ? [...rowSelectionModel, id]
                      : rowSelectionModel.filter((itemId) => itemId !== id),
                  );
                }}
              />
              {row.name}
            </label>
          );
        })}
      </div>
    );
  }
  return {
    DataGrid,
    gridVisibleColumnDefinitionsSelector: () => [],
    useGridApiContext: () => ({}),
    useGridSelector: () => [],
  };
});

vi.mock("src/components/data-table", async () => {
  const { default: DataTable } = await import(
    "src/components/data-table/DataTable"
  );
  function DataTablePagination({ page, pageSize, total, onPageChange }) {
    return (
      <div>
        <button
          type="button"
          disabled={(page + 1) * pageSize >= total}
          onClick={() => onPageChange(page + 1)}
        >
          Next page
        </button>
      </div>
    );
  }
  return { DataTable, DataTablePagination };
});
/* eslint-enable react/prop-types */

const atlas = { id: "atlas-id", name: "Atlas", files_uploaded: 1 };
const beacon = { id: "beacon-id", name: "Beacon", files_uploaded: 1 };
const cedar = { id: "cedar-id", name: "Cedar", files_uploaded: 1 };

const listKey = (page = 0, pageSize = 25, search = "") => [
  "knowledge-base",
  page,
  pageSize,
  search,
];
const response = (rows, total = rows.length) => ({
  data: { result: { table_data: rows, total_rows: total } },
});

let client;
let pages;

function seed(rows, { page = 0, pageSize = 25, search = "", total = rows.length } = {}) {
  const key = listKey(page, pageSize, search);
  const data = response(rows, total);
  pages.set(JSON.stringify(key), data);
  act(() => client.setQueryData(key, data));
}

function mountList(rows, total = rows.length) {
  seed(rows, { total });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <KnowledgeBaseData
          setHasData={vi.fn()}
          setShowHelp={vi.fn()}
          setCreateKnowledgeBase={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  pages = new Map();
  transport.get.mockImplementation((_url, config) => {
    const params = config?.params || {};
    const key = JSON.stringify(
      listKey(params.page_number ?? 0, params.page_size ?? 25, params.search ?? ""),
    );
    return Promise.resolve(pages.get(key) || response([]));
  });
  transport.delete.mockResolvedValue({ data: {} });
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("KnowledgeBaseData selection identity and scope", () => {
  it("clears selection when paginating to another page", async () => {
    seed([cedar], { page: 1, total: 26 });
    mountList([atlas, beacon], 26);

    const atlasBox = await screen.findByRole("checkbox", { name: "Atlas" });
    fireEvent.click(atlasBox);
    expect(atlasBox).toBeChecked();
    expect(screen.getByText(/1 selected/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    const cedarBox = await screen.findByRole("checkbox", { name: "Cedar" });

    expect(cedarBox).not.toBeChecked();
    expect(screen.queryByText(/\d+ selected/i)).not.toBeInTheDocument();
  });

  it("drops removed KBs and closes confirmation if a refresh removes a selected row", async () => {
    mountList([atlas, beacon]);

    fireEvent.click(await screen.findByRole("checkbox", { name: "Atlas" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "Beacon" }));
    fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    expect(await screen.findByRole("dialog")).toBeInTheDocument();

    seed([beacon]);

    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("checkbox", { name: "Beacon" })).toBeChecked();
    expect(screen.getByText(/1 selected/i)).toBeInTheDocument();
  });

  it("sends only the confirmed selected KB IDs when deleting", async () => {
    mountList([atlas, beacon]);

    fireEvent.click(await screen.findByRole("checkbox", { name: "Beacon" }));
    fireEvent.click(screen.getByRole("button", { name: /^delete$/i }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: /^delete$/i }));

    await waitFor(() =>
      expect(transport.delete).toHaveBeenCalledWith("/test/knowledge", {
        data: { kb_ids: ["beacon-id"] },
      }),
    );
  });
});
