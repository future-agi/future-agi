import React, { createRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { act, cleanup, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ObserveListView from "../ObserveListView";

const axiosGetMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: axiosGetMock },
  endpoints: {
    project: { projectObserveList: "/tracer/project/list_projects/" },
  },
}));
vi.mock("src/hooks/useSdkUrls", () => ({ useSdkUrls: () => null }));

/* eslint-disable react/prop-types */
vi.mock("../TagEditor", () => ({ default: () => null }));
vi.mock("../VolumeBarChart", () => ({ default: () => null }));

vi.mock("@mui/x-data-grid", () => {
  function DataGrid({
    rows,
    getRowId,
    rowSelectionModel,
    onRowSelectionModelChange,
    localeText,
  }) {
    return (
      <div>
        {rows.length === 0 ? <p>{localeText?.noRowsLabel}</p> : null}
        {rows.map((row) => {
          const id = getRowId ? getRowId(row) : row.id;
          return (
            <input
              key={id}
              type="checkbox"
              aria-label={row.name}
              checked={rowSelectionModel.includes(id)}
              onChange={(event) => {
                onRowSelectionModelChange(
                  event.target.checked
                    ? [...rowSelectionModel, id]
                    : rowSelectionModel.filter((selectedId) => selectedId !== id),
                );
              }}
            />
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

  function DataTablePagination({
    page,
    pageSize,
    total,
    onPageChange,
    onPageSizeChange,
  }) {
    return (
      <div>
        <span data-testid="page">{String(page)}</span>
        <span data-testid="total">{String(total)}</span>
        <button
          type="button"
          disabled={page === 0}
          onClick={() => onPageChange(page - 1)}
        >
          Previous
        </button>
        <button
          type="button"
          disabled={(page + 1) * pageSize >= total}
          onClick={() => onPageChange(page + 1)}
        >
          Next
        </button>
        <button type="button" onClick={() => onPageSizeChange(50)}>
          Show 50
        </button>
      </div>
    );
  }
  return { DataTable, DataTablePagination };
});
/* eslint-enable react/prop-types */

const theme = createTheme();

const makeProjects = (count) =>
  Array.from({ length: count }, (_, index) => ({
    id: `project-${index}`,
    name: `Project ${index}`,
    issues: 0,
    daily_volume: [],
  }));

let projects;
let client;

function responseFor(params = {}) {
  let population = projects;
  if (params.name) {
    population = population.filter((row) => row.name.includes(params.name));
  }
  const pageNumber = params.page_number ?? 0;
  const pageSize = params.page_size ?? 25;
  return {
    data: {
      status: true,
      result: {
        table: population.slice(
          pageNumber * pageSize,
          (pageNumber + 1) * pageSize,
        ),
        metadata: {
          total_rows: population.length,
          total_pages: Math.ceil(population.length / pageSize),
          page_number: pageNumber,
          page_size: pageSize,
        },
      },
    },
  };
}

function mountList(props = {}) {
  const ref = createRef();
  const setSelectedRowsData = vi.fn();
  const renderView = (nextProps = {}) => (
    <QueryClientProvider client={client}>
      <ObserveListView
        ref={ref}
        setSelectedRowsData={setSelectedRowsData}
        {...props}
        {...nextProps}
      />
    </QueryClientProvider>
  );
  const view = render(renderView(), { theme });
  return {
    ref,
    setSelectedRowsData,
    update: (nextProps) => view.rerender(renderView(nextProps)),
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  projects = makeProjects(51);
  axiosGetMock.mockImplementation((_url, config) =>
    Promise.resolve(responseFor(config?.params)),
  );
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("ObserveListView selection scope and pagination", () => {
  it("clears selected projects when moving to another page", async () => {
    const { setSelectedRowsData } = mountList();
    const firstBox = await screen.findByRole("checkbox", { name: "Project 0" });
    fireEvent.click(firstBox);
    expect(firstBox).toBeChecked();
    expect(setSelectedRowsData).toHaveBeenLastCalledWith(["project-0"]);

    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("checkbox", { name: "Project 25" });

    expect(screen.getByTestId("page")).toHaveTextContent("1");
    expect(setSelectedRowsData).toHaveBeenLastCalledWith([]);
    expect(
      screen.getByRole("checkbox", { name: "Project 25" }),
    ).not.toBeChecked();
  });

  it("clears parent selection through the imperative clearSelection handle", async () => {
    const { ref, setSelectedRowsData } = mountList();
    const firstBox = await screen.findByRole("checkbox", { name: "Project 0" });
    fireEvent.click(firstBox);
    expect(setSelectedRowsData).toHaveBeenLastCalledWith(["project-0"]);

    act(() => ref.current.clearSelection());

    expect(setSelectedRowsData).toHaveBeenLastCalledWith([]);
    expect(firstBox).not.toBeChecked();
  });

  it("clamps the page back when deletion removes the last item on the final page", async () => {
    const { setSelectedRowsData } = mountList();
    await screen.findByRole("checkbox", { name: "Project 0" });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByRole("checkbox", { name: "Project 25" });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const lastBox = await screen.findByRole("checkbox", { name: "Project 50" });
    fireEvent.click(lastBox);
    expect(setSelectedRowsData).toHaveBeenLastCalledWith(["project-50"]);

    projects = projects.slice(0, 50);
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["observe-projects"] });
    });

    await waitFor(() =>
      expect(screen.getByTestId("page")).toHaveTextContent("1"),
    );
    await screen.findByRole("checkbox", { name: "Project 25" });
    expect(setSelectedRowsData).toHaveBeenLastCalledWith([]);
  });

  it("keeps the selection when a refetch returns the same projects", async () => {
    const { setSelectedRowsData } = mountList();
    fireEvent.click(await screen.findByRole("checkbox", { name: "Project 0" }));
    axiosGetMock.mockClear();

    // A changed value, so the table gets new row objects for the same ids.
    projects = makeProjects(51).map((row) => ({ ...row, issues: 1 }));
    await act(async () => {
      await client.invalidateQueries({ queryKey: ["observe-projects"] });
    });

    expect(axiosGetMock).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("checkbox", { name: "Project 0" })).toBeChecked();
    expect(setSelectedRowsData).toHaveBeenLastCalledWith(["project-0"]);
  });

  it("clears a selection made before the typed search applies", async () => {
    const { update, setSelectedRowsData } = mountList({ searchQuery: "" });
    await screen.findByRole("checkbox", { name: "Project 1" });

    update({ searchQuery: "Project 1" });
    fireEvent.click(screen.getByRole("checkbox", { name: "Project 1" }));
    expect(setSelectedRowsData).toHaveBeenLastCalledWith(["project-1"]);

    // The search applies once typing pauses; the same project stays listed.
    await waitFor(
      () => expect(screen.getByTestId("total")).toHaveTextContent("11"),
      { timeout: 3000 },
    );
    expect(setSelectedRowsData).toHaveBeenLastCalledWith([]);
    expect(
      screen.getByRole("checkbox", { name: "Project 1" }),
    ).not.toBeChecked();
  });

  it("preserves later-page selection when equivalent empty filters are recreated", async () => {
    const { update, setSelectedRowsData } = mountList({ filters: [] });
    await screen.findByRole("checkbox", { name: "Project 0" });
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    const box25 = await screen.findByRole("checkbox", { name: "Project 25" });
    fireEvent.click(box25);
    axiosGetMock.mockClear();

    update({ filters: [] });

    expect(screen.getByTestId("page")).toHaveTextContent("1");
    expect(screen.getByRole("checkbox", { name: "Project 25" })).toBeChecked();
    expect(setSelectedRowsData).toHaveBeenLastCalledWith(["project-25"]);
    expect(axiosGetMock).not.toHaveBeenCalled();
  });
});
