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

describe("AgentListView pagination placeholderData", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("keeps previous page rows visible while the next page is loading", async () => {
    let resolvePage2;
    const page2Promise = new Promise((resolve) => {
      resolvePage2 = resolve;
    });

    mocks.get.mockImplementation((_url, config) => {
      if (config.params.page_number === 1) {
        return Promise.resolve(makeReply([{ id: "g-1", name: "Page 1 Agent" }]));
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

    // Previous page rows remain visible and table does not flash loading
    expect(screen.getByText("Page 1 Agent")).toBeInTheDocument();
    expect(screen.getByTestId("agents-table")).toHaveAttribute(
      "data-loading",
      "false",
    );

    resolvePage2(makeReply([{ id: "g-26", name: "Page 2 Agent" }]));
    expect(await screen.findByText("Page 2 Agent")).toBeInTheDocument();
  });
});
