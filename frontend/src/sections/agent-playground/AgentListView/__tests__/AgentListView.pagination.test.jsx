import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import AgentListView from "../AgentListView";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mocks.get(...args) },
  endpoints: { agentPlayground: { listGraphs: "/agent-playground/graphs/" } },
}));

vi.mock("src/sections/agent-playground/hooks/useCanEditAgent", () => ({
  default: () => ({ canCreate: true, canUpdate: true, canDelete: true }),
}));

vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useCreateGraph: () => ({ mutate: vi.fn(), isPending: false }),
  useDeleteGraphs: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/agent-playground/AgentEmptyState", () => ({
  default: () => <div>No agents yet</div>,
}));

vi.mock("src/components/data-table", () => {
  function DataTable({ data, isLoading }) {
    return (
      <div data-testid="agents-table" data-loading={String(isLoading)}>
        {data.map((row) => (
          <div key={row.id}>{row.name}</div>
        ))}
      </div>
    );
  }
  DataTable.propTypes = {
    data: PropTypes.array.isRequired,
    isLoading: PropTypes.bool,
  };

  function DataTablePagination({ page, onPageChange }) {
    return (
      <button
        type="button"
        data-testid="next-page"
        onClick={() => onPageChange(page + 1)}
      >
        Next page
      </button>
    );
  }
  DataTablePagination.propTypes = {
    page: PropTypes.number.isRequired,
    onPageChange: PropTypes.func.isRequired,
  };

  return { DataTable, DataTablePagination };
});

const makeReply = (graphs, total = 30) => ({
  data: {
    result: {
      graphs: graphs.map((g) => ({
        id: g.id,
        name: g.name,
        description: "",
        node_count: 1,
        created_by: { name: "Alex" },
        collaborators: [],
        active_version_id: "v-1",
        created_at: "2026-11-01T10:00:00Z",
        updated_at: "2026-11-02T10:00:00Z",
      })),
      metadata: { total_count: total },
    },
  },
});

const phone = (on) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: on && query.includes("max-width"),
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
};

const renderList = (queryOptions) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, ...queryOptions } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter>
        <AgentListView embedded />
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

describe("AgentListView pagination placeholderData", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    phone(false);
  });

  it("marks the phone cards busy while the next page is loading", async () => {
    phone(true);
    mocks.get.mockImplementation((_url, config) =>
      config.params.page_number === 1
        ? Promise.resolve(makeReply([{ id: "g-1", name: "Page 1 Agent" }]))
        : new Promise(() => {}),
    );
    renderList();
    await screen.findByText("Page 1 Agent");

    fireEvent.click(screen.getByTestId("next-page"));

    await waitFor(() =>
      expect(screen.getByRole("list", { name: "Agents" })).toHaveAttribute(
        "aria-busy",
        "true",
      ),
    );
  });

  it("does not say there are no agents while a cleared search is loading", async () => {
    let unfilteredLoads = 0;
    mocks.get.mockImplementation((_url, config) => {
      if (config.params.search) return Promise.resolve(makeReply([], 0));
      unfilteredLoads += 1;
      return unfilteredLoads === 1
        ? Promise.resolve(makeReply([{ id: "g-1", name: "My Agent" }], 1))
        : new Promise(() => {});
    });
    renderList({ gcTime: 0 });
    await screen.findByText("My Agent");

    const search = screen.getByPlaceholderText("Search");
    fireEvent.change(search, { target: { value: "zzz" } });
    await waitFor(
      () => expect(screen.queryByText("My Agent")).not.toBeInTheDocument(),
      { timeout: 3000 },
    );

    fireEvent.change(search, { target: { value: "" } });
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(3), {
      timeout: 3000,
    });

    expect(screen.queryByText("No agents yet")).not.toBeInTheDocument();
  });

  it("keeps previous page rows visible and loading while the next page loads", async () => {
    let resolvePage2;
    const page2Promise = new Promise((resolve) => {
      resolvePage2 = resolve;
    });

    mocks.get.mockImplementation((_url, config) => {
      if (config.params.page_number === 1) {
        return Promise.resolve(
          makeReply([{ id: "g-1", name: "Page 1 Agent" }]),
        );
      }
      if (config.params.page_number === 2) {
        return page2Promise;
      }
      throw new Error(`Unexpected page: ${config.params.page_number}`);
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <AgentListView embedded />
        </MemoryRouter>
      </QueryClientProvider>,
    );

    expect(await screen.findByText("Page 1 Agent")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("next-page"));

    await waitFor(() =>
      expect(mocks.get).toHaveBeenCalledWith(
        "/agent-playground/graphs/",
        expect.objectContaining({
          params: expect.objectContaining({ page_number: 2 }),
        }),
      ),
    );

    expect(screen.getByText("Page 1 Agent")).toBeInTheDocument();
    expect(screen.getByTestId("agents-table")).toHaveAttribute(
      "data-loading",
      "true",
    );

    resolvePage2(makeReply([{ id: "g-26", name: "Page 2 Agent" }]));
    expect(await screen.findByText("Page 2 Agent")).toBeInTheDocument();
  });
});
