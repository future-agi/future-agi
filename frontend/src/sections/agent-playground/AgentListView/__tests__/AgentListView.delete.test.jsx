/* eslint-disable react/prop-types */
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import AgentListView from "../AgentListView";

// ---------------------------------------------------------------------------
// Mocks
// ---------------------------------------------------------------------------
vi.mock("react-router", () => ({ useNavigate: () => vi.fn() }));

vi.mock("../../store", () => ({
  useAgentPlaygroundStoreShallow: () => ({ setCurrentAgent: vi.fn() }),
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canCreate: true, canUpdate: true, canDelete: true }),
}));

const mockDeleteMutate = vi.fn();
vi.mock("../../../../api/agent-playground/agent-playground", () => ({
  useDeleteGraphs: () => ({ mutate: mockDeleteMutate, isPending: false }),
  useCreateGraph: () => ({ mutate: vi.fn(), isPending: false }),
}));

// The list the server returns; tests swap it to simulate a refresh.
const mockGraphs = { current: [] };
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() =>
      Promise.resolve({
        data: {
          result: {
            graphs: mockGraphs.current,
            metadata: { total_count: mockGraphs.current.length },
          },
        },
      }),
    ),
  },
  endpoints: { agentPlayground: { listGraphs: "/graphs/" } },
}));

// The table reports the selection by row position, as the real one does.
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, rowSelection, onRowSelectionChange }) => (
    <ul>
      {(data || []).map((row, idx) => (
        <li key={row.id}>
          <input
            type="checkbox"
            aria-label={`select ${row.name}`}
            checked={Boolean(rowSelection?.[idx])}
            onChange={(e) => {
              const next = { ...rowSelection };
              if (e.target.checked) next[idx] = true;
              else delete next[idx];
              onRowSelectionChange(next);
            }}
          />
          {row.name}
        </li>
      ))}
    </ul>
  ),
  DataTablePagination: () => null,
}));

vi.mock("src/components/selection-bar", () => ({
  default: ({ count, actions }) => (
    <div data-testid="selection-bar" data-count={count}>
      {actions.map((action) => (
        <button key={action.label} type="button" onClick={action.onClick}>
          {action.label}
        </button>
      ))}
    </div>
  ),
}));

vi.mock("../../components/DeleteAgentsDialog", () => ({
  default: ({ open, onConfirm, agentCount }) =>
    open ? (
      <div data-testid="delete-dialog" data-count={agentCount}>
        <button type="button" onClick={onConfirm}>
          Confirm delete
        </button>
      </div>
    ) : null,
}));

vi.mock("src/components/page-header", () => ({ default: () => null }));

const graph = (id, name) => ({
  id,
  name,
  created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z",
  collaborators: [],
});

const renderList = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <AgentListView embedded />
    </QueryClientProvider>,
  );
  return queryClient;
};

const refreshList = async (queryClient, graphs) => {
  mockGraphs.current = graphs;
  await act(async () => {
    await queryClient.invalidateQueries({
      queryKey: ["agent-playground", "graphs"],
    });
  });
};

beforeEach(() => {
  mockDeleteMutate.mockReset();
  mockGraphs.current = [graph("id-a", "Agent A"), graph("id-b", "Agent B")];
});

describe("AgentListView bulk delete", () => {
  it("deletes the selected agent when the list refreshes before confirm", async () => {
    const queryClient = renderList();
    fireEvent.click(await screen.findByLabelText("select Agent A"));
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(screen.getByTestId("delete-dialog").dataset.count).toBe("1");

    // A new agent appears at the top while the dialog is open.
    await refreshList(queryClient, [
      graph("id-new", "Agent New"),
      graph("id-a", "Agent A"),
      graph("id-b", "Agent B"),
    ]);
    await screen.findByLabelText("select Agent New");

    fireEvent.click(screen.getByRole("button", { name: "Confirm delete" }));
    expect(mockDeleteMutate).toHaveBeenCalledTimes(1);
    expect(mockDeleteMutate.mock.calls[0][0]).toEqual({ ids: ["id-a"] });
  });

  it("keeps the selection on the same agent when the list refreshes", async () => {
    const queryClient = renderList();
    fireEvent.click(await screen.findByLabelText("select Agent A"));

    await refreshList(queryClient, [
      graph("id-new", "Agent New"),
      graph("id-a", "Agent A"),
      graph("id-b", "Agent B"),
    ]);
    await screen.findByLabelText("select Agent New");

    await waitFor(() =>
      expect(screen.getByLabelText("select Agent A")).toBeChecked(),
    );
    expect(screen.getByLabelText("select Agent New")).not.toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm delete" }));
    expect(mockDeleteMutate.mock.calls[0][0]).toEqual({ ids: ["id-a"] });
  });
});
