import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import AgentListView from "../AgentListView";

// One agent as the list endpoint returns it, with only the fields used here.
type ServerGraph = { id: string; name: string };

type ListRequest = { params: Record<string, unknown> };

type ListResponse = {
  data: {
    result: { graphs: ServerGraph[]; metadata: { total_count: number } };
  };
};

// The body the bulk delete request posts.
type DeleteBody = {
  select_all?: boolean;
  ids?: string[];
  exclude_ids?: string[];
};

type PostResponse = { data: { status: boolean } };

// The table's selection: row id -> selected.
type RowSelection = Record<string, boolean>;

type DataTableStubProps = {
  data: ServerGraph[];
  rowSelection: RowSelection;
  onRowSelectionChange: (selection: RowSelection) => void;
  getRowId?: (row: ServerGraph) => string;
};

type DeleteDialogStubProps = {
  open: boolean;
  onConfirm: () => void;
  agentCount: number;
};

const mocks = vi.hoisted(() => ({
  get: vi.fn<(url: string, config: ListRequest) => Promise<ListResponse>>(),
  post: vi.fn<(url: string, body: DeleteBody) => Promise<PostResponse>>(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get, post: mocks.post },
  endpoints: {
    agentPlayground: {
      listGraphs: "/agent-playground/graphs/",
      deleteGraphs: "/agent-playground/graphs/delete/",
    },
  },
}));

vi.mock("../../hooks/useCanEditAgent", () => ({
  default: () => ({ canCreate: true, canUpdate: true, canDelete: true }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

// Like the real table, the stub keys selection by getRowId (record ID), and
// its select-all box selects every row on the current page.
vi.mock("src/components/data-table", () => ({
  DataTable: ({
    data,
    rowSelection,
    onRowSelectionChange,
    getRowId,
  }: DataTableStubProps) => {
    const idOf = (row: ServerGraph) => (getRowId ? getRowId(row) : row.id);
    return (
      <div>
        <label>
          <input
            type="checkbox"
            onChange={() =>
              onRowSelectionChange(
                Object.fromEntries(
                  data.map((row) => [idOf(row), true] as const),
                ),
              )
            }
          />
          Select all
        </label>
        {data.map((row) => {
          const rowId = idOf(row);
          return (
            <label key={row.id}>
              <input
                type="checkbox"
                checked={Boolean(rowSelection[rowId])}
                onChange={(event) =>
                  onRowSelectionChange({
                    ...rowSelection,
                    [rowId]: event.target.checked,
                  })
                }
              />
              {row.name}
            </label>
          );
        })}
      </div>
    );
  },
  DataTablePagination: () => null,
}));

vi.mock("../../components/DeleteAgentsDialog", () => ({
  default: ({ open, onConfirm, agentCount }: DeleteDialogStubProps) =>
    open ? (
      <div data-testid="delete-dialog">
        <span data-testid="delete-count">{agentCount}</span>
        <button type="button" onClick={onConfirm}>
          Confirm delete
        </button>
      </div>
    ) : null,
}));

const AGENT_A: ServerGraph = { id: "agent-a", name: "Agent A" };
const AGENT_B: ServerGraph = { id: "agent-b", name: "Agent B" };
const AGENT_C: ServerGraph = { id: "agent-c", name: "Agent C" };
const NEW_AGENT: ServerGraph = { id: "agent-new", name: "New agent" };

// The agents the list endpoint returns; a test swaps them to refresh the list.
const server: { graphs: ServerGraph[] } = { graphs: [] };

const renderAgentList = (graphs: ServerGraph[]): QueryClient => {
  server.graphs = graphs;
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
  return queryClient;
};

// Serves a new list and refetches it, as a background refresh of the list
// does while the delete dialog is open.
const refreshList = async (
  queryClient: QueryClient,
  graphs: ServerGraph[],
): Promise<void> => {
  server.graphs = graphs;
  await act(async () => {
    await queryClient.invalidateQueries({
      queryKey: ["agent-playground", "graphs"],
    });
  });
};

const openDeleteDialog = (): void => {
  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
};

const confirmDelete = (): void => {
  fireEvent.click(screen.getByRole("button", { name: "Confirm delete" }));
};

const dialogCount = (): string | null =>
  screen.getByTestId("delete-count").textContent;

// The body of the one delete request the list sent.
const sentDelete = async (): Promise<DeleteBody> => {
  await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
  const [url, body] = mocks.post.mock.calls[0];
  expect(url).toBe("/agent-playground/graphs/delete/");
  return body;
};

beforeEach(() => {
  mocks.get.mockReset();
  mocks.post.mockReset();
  mocks.get.mockImplementation(() =>
    Promise.resolve({
      data: {
        result: {
          graphs: server.graphs,
          metadata: { total_count: server.graphs.length },
        },
      },
    }),
  );
  mocks.post.mockResolvedValue({ data: { status: true } });
});

describe("AgentListView bulk delete", () => {
  it("reloads the list once after a delete", async () => {
    renderAgentList([AGENT_A, AGENT_B]);
    fireEvent.click(await screen.findByLabelText("Agent A"));
    openDeleteDialog();
    const loadsBeforeDelete = mocks.get.mock.calls.length;

    server.graphs = [AGENT_B];
    confirmDelete();

    await waitFor(() => expect(screen.queryByLabelText("Agent A")).toBeNull());
    expect(mocks.get).toHaveBeenCalledTimes(loadsBeforeDelete + 1);
  });

  it("deletes only the selected agent when a new agent appears at the top before confirm", async () => {
    const queryClient = renderAgentList([AGENT_A, AGENT_B]);
    fireEvent.click(await screen.findByLabelText("Agent A"));
    openDeleteDialog();
    expect(dialogCount()).toBe("1");

    await refreshList(queryClient, [NEW_AGENT, AGENT_A, AGENT_B]);
    expect(await screen.findByLabelText("New agent")).toBeInTheDocument();

    confirmDelete();
    expect((await sentDelete()).ids).toEqual(["agent-a"]);
  });

  it("keeps the tick on the selected agent when a new agent appears at the top before the dialog opens", async () => {
    const queryClient = renderAgentList([AGENT_A, AGENT_B]);
    fireEvent.click(await screen.findByLabelText("Agent A"));

    await refreshList(queryClient, [NEW_AGENT, AGENT_A, AGENT_B]);
    expect(await screen.findByLabelText("New agent")).not.toBeChecked();
    expect(screen.getByLabelText("Agent A")).toBeChecked();

    openDeleteDialog();
    expect(dialogCount()).toBe("1");
    confirmDelete();
    expect((await sentDelete()).ids).toEqual(["agent-a"]);
  });

  it("keeps the dialog count and request on the agents captured at open when one of them leaves the page", async () => {
    const queryClient = renderAgentList([AGENT_A, AGENT_B, AGENT_C]);
    fireEvent.click(await screen.findByLabelText("Agent B"));
    fireEvent.click(screen.getByLabelText("Agent C"));
    openDeleteDialog();
    expect(dialogCount()).toBe("2");

    // Agent C leaves the page while the dialog is open.
    await refreshList(queryClient, [AGENT_A, AGENT_B]);
    await waitFor(() => expect(screen.queryByLabelText("Agent C")).toBeNull());

    expect(dialogCount()).toBe("2");
    confirmDelete();
    expect((await sentDelete()).ids).toEqual(["agent-b", "agent-c"]);
  });

  it("deletes the agents captured by select all when a new agent appears at the top before confirm", async () => {
    const queryClient = renderAgentList([AGENT_A, AGENT_B, AGENT_C]);
    await screen.findByLabelText("Agent A");
    fireEvent.click(screen.getByLabelText("Select all"));
    openDeleteDialog();
    expect(dialogCount()).toBe("3");

    await refreshList(queryClient, [NEW_AGENT, AGENT_A, AGENT_B, AGENT_C]);
    expect(await screen.findByLabelText("New agent")).toBeInTheDocument();

    expect(dialogCount()).toBe("3");
    confirmDelete();
    const body = await sentDelete();
    expect(body.ids).toEqual(["agent-a", "agent-b", "agent-c"]);
    expect(body.select_all).toBeFalsy();
  });
});
