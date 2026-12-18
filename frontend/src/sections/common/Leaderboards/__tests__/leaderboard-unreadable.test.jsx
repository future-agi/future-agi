import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import LeaderboardBoard from "../LeaderboardBoard";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({
  list: {},
  board: {},
  remove: { mutateAsync: vi.fn(), mutate: vi.fn() },
  update: { mutateAsync: vi.fn(), mutate: vi.fn() },
  create: { mutateAsync: vi.fn() },
  navigate: vi.fn(),
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useBoardDatasets: () => ({ data: [] }),
  useLeaderboardsList: () => h.list,
  useBoardLeader: () => ({ isLoading: true }),
  useLeaderboard: () => h.board,
  useBoardOptions: () => ({ columns: [], catalog: [], loading: false }),
  useCreateLeaderboard: () => h.create,
  useUpdateLeaderboard: () => h.update,
  useDeleteLeaderboard: () => h.remove,
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => h.navigate,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const OVER = "Leaderboard exceeds 10000 runs";
const summary = (over) => ({
  id: over ? "grown" : "fine",
  name: over ? "Grown board" : "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
  datasets: [{ id: "dataset", name: "Examples" }],
  unavailable_dataset_count: 0,
  row_count: over ? null : 0,
  read_error: over ? OVER : null,
});

beforeEach(() => {
  vi.clearAllMocks();
  h.list = { data: [], isLoading: false };
  h.board = { isLoading: false, isError: false, data: null, refetch: vi.fn() };
  h.remove.isPending = false;
  h.update.isPending = false;
  h.create.isPending = false;
});
afterEach(cleanup);

describe("a leaderboard whose runs cannot be read", () => {
  it("is listed with the reason instead of a run count", () => {
    h.list = { data: [summary(false), summary(true)], isLoading: false };
    render(<LeaderboardsList />);
    const rows = screen.getAllByTestId("leaderboards-list-row");
    expect(rows.map((r) => r.dataset.boardId)).toEqual(["fine", "grown"]);
    const counts = rows.map(
      (r) => within(r).getByTestId("leaderboards-list-runs").textContent,
    );
    expect(counts).toEqual(["0", "Not readable"]);
    expect(
      within(rows[1]).getByTestId("leaderboards-list-runs"),
    ).toHaveAttribute("title", OVER);
  });

  it("still offers Delete when the board exists but its runs cannot be read", async () => {
    h.board = {
      isLoading: false,
      isError: true,
      data: null,
      // The axios interceptor rejects with the body plus statusCode.
      error: { status: false, result: OVER, statusCode: 409 },
      refetch: vi.fn(),
    };
    h.remove.mutateAsync.mockResolvedValue({});
    render(<LeaderboardBoard id="grown" />);
    expect(screen.getByText(OVER)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(h.remove.mutateAsync).toHaveBeenCalledWith("grown"),
    );
    expect(h.remove.mutateAsync).toHaveBeenCalledTimes(1);
    await waitFor(() =>
      expect(h.navigate).toHaveBeenCalledWith(
        "/dashboard/develop/leaderboards",
      ),
    );
  });

  it("offers no Delete for a board that does not exist", () => {
    h.board = {
      isLoading: false,
      isError: true,
      data: null,
      error: {
        status: false,
        result: "Leaderboard not found",
        statusCode: 404,
      },
      refetch: vi.fn(),
    };
    render(<LeaderboardBoard id="gone" />);
    expect(
      screen.getByText("This leaderboard does not exist"),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Delete" }),
    ).not.toBeInTheDocument();
    // Retrying cannot bring back a missing board.
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "All leaderboards" }),
    ).toBeInTheDocument();
  });
});

describe("sources the caller cannot read", () => {
  it("are flagged on the list by count", () => {
    h.list = {
      data: [{ ...summary(false), unavailable_dataset_count: 2 }],
      isLoading: false,
    };
    render(<LeaderboardsList />);
    const row = screen.getByTestId("leaderboards-list-row");
    expect(
      within(row).getByText("2 datasets you can't open"),
    ).toBeInTheDocument();
  });

  it("are flagged on the board by count", () => {
    h.board = {
      isLoading: false,
      isError: false,
      data: {
        definition: { ...summary(false), dataset_ids: ["dataset"] },
        datasets: [{ id: "dataset", name: "Examples" }],
        columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
        rows: [],
        unranked: [],
        matched: 0,
        left_out: { no_value: 0, not_finished: 0 },
        filter_error: null,
        unavailable_dataset_count: 1,
      },
      refetch: vi.fn(),
    };
    render(<LeaderboardBoard id="fine" />);
    const banner = screen.getByTestId("leaderboard-unavailable");
    expect(banner).toHaveTextContent("1 dataset you can't open");
    expect(banner).toHaveTextContent(
      "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.",
    );
  });
});
