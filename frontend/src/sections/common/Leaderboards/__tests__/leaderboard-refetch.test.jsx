import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardBoard from "../LeaderboardBoard";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({
  board: {},
  list: {},
  update: { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false },
  remove: { mutateAsync: vi.fn(), isPending: false },
  create: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboard: () => h.board,
  useLeaderboardsList: () => h.list,
  useBoardLeader: () => ({ isLoading: true }),
  useUpdateLeaderboard: () => h.update,
  useDeleteLeaderboard: () => h.remove,
  useCreateLeaderboard: () => h.create,
  useBoardDatasets: () => ({ data: [{ id: "dataset", name: "Examples" }] }),
  useBoardOptions: () => ({
    columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
    catalog: [],
    loading: false,
  }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const definition = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
  updated_at: "2026-01-01T00:00:00Z",
};
const board = {
  definition,
  datasets: [{ id: "dataset", name: "Examples" }],
  columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
  rows: [
    {
      run_id: "run",
      experiment_id: null,
      dataset_id: "dataset",
      dataset: "Examples",
      label: "#1",
      name: "Candidate",
      rank: 1,
      values: { "eval:quality": 0.5 },
      n: { "eval:quality": 2 },
    },
  ],
  unranked: [],
  matched: 1,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 0,
};
// The axios interceptor rejects with the response body plus statusCode.
const refused = (statusCode, result) => ({ status: false, result, statusCode });

beforeEach(() => {
  vi.clearAllMocks();
  h.board = { data: board, isLoading: false, isError: false, refetch: vi.fn() };
  h.list = { data: [], isLoading: false, isError: false, refetch: vi.fn() };
});
afterEach(cleanup);

describe("a failed background read keeps what the user already has", () => {
  it("keeps the ranked board and an open edit draft", () => {
    const view = render(<LeaderboardBoard id="board" />);
    fireEvent.click(screen.getByRole("button", { name: "Edit" }));
    const dialog = screen.getByRole("dialog");
    const name = within(dialog).getByRole("textbox", { name: "Name" });
    fireEvent.change(name, { target: { value: "Draft name" } });

    h.board = {
      ...h.board,
      isError: true,
      error: refused(409, "Runs changed while loading; retry"),
    };
    view.rerender(<LeaderboardBoard id="board" />);

    expect(screen.getByRole("dialog")).toBe(dialog);
    expect(
      within(screen.getByRole("dialog")).getByRole("textbox", { name: "Name" }),
    ).toHaveValue("Draft name");
    expect(screen.getByTestId("leaderboard-board")).toBeInTheDocument();
    expect(screen.getAllByTestId("leaderboard-row")).toHaveLength(1);
    expect(
      screen.queryByText("Could not load this leaderboard"),
    ).not.toBeInTheDocument();
    const alert = screen.getByTestId("leaderboard-refresh-error");
    expect(alert).toHaveTextContent("Runs changed while loading; retry");
    // The open modal hides the page behind it from the accessibility tree.
    fireEvent.click(
      within(alert).getByRole("button", { name: "Retry", hidden: true }),
    );
    expect(h.board.refetch).toHaveBeenCalledTimes(1);
  });

  it("keeps the listed boards when a refresh fails", () => {
    h.list = {
      data: [
        {
          ...definition,
          datasets: board.datasets,
          row_count: 1,
          read_error: null,
          unavailable_dataset_count: 0,
          created_by: "Owner",
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
      isLoading: false,
      isError: true,
      error: refused(500, "Server unavailable"),
      refetch: vi.fn(),
    };
    render(<LeaderboardsList />);
    expect(screen.getAllByTestId("leaderboards-list-row")).toHaveLength(1);
    expect(
      screen.queryByText("Could not load leaderboards"),
    ).not.toBeInTheDocument();
    const alert = screen.getByTestId("leaderboards-refresh-error");
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(h.list.refetch).toHaveBeenCalledTimes(1);
  });

  it("still explains a first read that failed", () => {
    h.list = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: refused(500, "Server unavailable"),
      refetch: vi.fn(),
    };
    render(<LeaderboardsList />);
    expect(screen.getByText("Could not load leaderboards")).toBeInTheDocument();
  });
});
