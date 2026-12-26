import { QueryClient } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { agentKeys } from "src/api/agents/agentKeys";
import axios from "src/utils/axios";
import { render } from "src/utils/test-utils";
import AgentDefinitions from "../AgentDefinitions";

interface TableProps {
  data: { agent_name: string }[];
  isLoading: boolean;
  emptyMessage: string;
}

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, isLoading, emptyMessage }: TableProps) => (
    <div data-testid="table">
      {isLoading
        ? "loading"
        : data.map((row) => row.agent_name).join() || emptyMessage}
    </div>
  ),
  DataTablePagination: ({
    onPageChange,
  }: {
    onPageChange: (page: number) => void;
  }) => <button onClick={() => onPageChange(1)}>Next page</button>,
}));

const get = vi.mocked(axios.get);
const listOf = (...names: string[]) => ({
  data: {
    count: names.length,
    results: names.map((name) => ({ id: name, agent_name: name })),
  },
});
const table = () => screen.getByTestId("table");
const search = (value: string) =>
  fireEvent.change(screen.getByPlaceholderText("Search"), {
    target: { value },
  });

function holdNextRead() {
  let answer: (response: unknown) => void = () => {};
  get.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        answer = resolve;
      }),
  );
  return (response: unknown) => act(async () => answer(response));
}

beforeEach(() => {
  get.mockReset();
});

describe("AgentDefinitions", () => {
  it("keeps the rows on screen while the next page loads", async () => {
    get.mockResolvedValueOnce(listOf("First agent"));
    render(<AgentDefinitions />);
    await waitFor(() => expect(table()).toHaveTextContent("First agent"));
    const answer = holdNextRead();

    fireEvent.click(screen.getByText("Next page"));

    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    expect(table()).toHaveTextContent("First agent");
    await answer(listOf("Second agent"));
    await waitFor(() => expect(table()).toHaveTextContent("Second agent"));
  });

  it("doesn't welcome someone with agents while a search that found none is cleared", async () => {
    const queryClient = new QueryClient();
    get.mockResolvedValueOnce(listOf("First agent"));
    render(<AgentDefinitions />, { queryClient });
    await waitFor(() => expect(table()).toHaveTextContent("First agent"));
    get.mockResolvedValueOnce(listOf());
    search("nothing like this");
    await waitFor(() =>
      expect(table()).toHaveTextContent("No agent definitions found"),
    );
    // The first list is dropped from the cache a minute after it was left.
    queryClient.removeQueries({
      queryKey: agentKeys.definitionPage({ page: 0, pageSize: 25, search: "" }),
    });
    const answer = holdNextRead();

    search("");

    await waitFor(() => expect(get).toHaveBeenCalledTimes(3));
    expect(screen.queryByText("Welcome to Agent Simulation")).toBeNull();
    expect(table()).toHaveTextContent("loading");
    await answer(listOf("First agent"));
    await waitFor(() => expect(table()).toHaveTextContent("First agent"));
  });
});
