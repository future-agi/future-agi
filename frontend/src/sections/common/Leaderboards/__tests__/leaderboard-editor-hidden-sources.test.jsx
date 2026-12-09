// Edit datasets on a board with a source the reader cannot open: the dialog
// lists it, says why Save waits, and saves once it is removed.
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
import LeaderboardEditor from "../LeaderboardEditor";
import { enqueueSnackbar } from "notistack";

const h = vi.hoisted(() => ({
  board: {},
  options: {},
  update: { mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false },
  remove: { mutateAsync: vi.fn(), isPending: false },
  create: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboard: () => h.board,
  useUpdateLeaderboard: () => h.update,
  useDeleteLeaderboard: () => h.remove,
  useCreateLeaderboard: () => h.create,
  useBoardDatasets: () => ({ data: [{ id: "dataset", name: "Examples" }] }),
  useBoardOptions: () => h.options,
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const LOADED = "2026-01-02T03:04:05.123456Z";
// The read lists only the sources this reader can open.
const initial = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
  updated_at: LOADED,
};
const columns = [{ key: "eval:quality", label: "Quality", kind: "eval" }];
const board = {
  definition: initial,
  datasets: [{ id: "dataset", name: "Examples" }],
  columns,
  rows: [],
  unranked: [],
  matched: 0,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 1,
};

beforeEach(() => {
  vi.clearAllMocks();
  h.board = { data: board, isLoading: false, isError: false, refetch: vi.fn() };
  h.options = { columns, catalog: [], loading: false };
});
afterEach(cleanup);

describe("Edit datasets with a source the reader cannot open", () => {
  it("lists it from the board's banner", async () => {
    render(<LeaderboardBoard id="board" />);
    const banner = screen.getByTestId("leaderboard-unavailable");
    fireEvent.click(
      within(banner).getByRole("button", { name: "Edit datasets" }),
    );
    const dialog = await screen.findByRole("dialog");
    const row = within(dialog).getByTestId("leaderboard-editor-hidden-sources");
    expect(row).toHaveTextContent("1 dataset you can't open");
    expect(row).toHaveTextContent(
      "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.",
    );
    expect(
      within(row).getByRole("button", { name: "Remove" }),
    ).toBeInTheDocument();
  });

  it("says why Save waits, then saves the readable sources once it is removed", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: initial } },
    });
    const onClose = vi.fn();
    render(
      <LeaderboardEditor
        open
        initial={initial}
        unavailableCount={1}
        onClose={onClose}
      />,
    );
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    expect(screen.getByTestId("leaderboard-create-hint")).toHaveTextContent(
      "To save, remove the dataset you can't open.",
    );

    const row = screen.getByTestId("leaderboard-editor-hidden-sources");
    fireEvent.click(within(row).getByRole("button", { name: "Remove" }));
    expect(
      screen.queryByTestId("leaderboard-editor-hidden-sources"),
    ).toBeNull();
    expect(screen.queryByTestId("leaderboard-create-hint")).toBeNull();
    expect(save).toBeEnabled();

    fireEvent.click(save);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(h.update.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "board",
        dataset_ids: ["dataset"],
        updated_at: LOADED,
      }),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Leaderboard saved. Removed 1 dataset you can't open.",
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("names the count when several sources cannot be opened", () => {
    render(
      <LeaderboardEditor
        open
        initial={initial}
        unavailableCount={2}
        onClose={vi.fn()}
      />,
    );
    expect(
      screen.getByTestId("leaderboard-editor-hidden-sources"),
    ).toHaveTextContent("2 datasets you can't open");
    expect(screen.getByTestId("leaderboard-create-hint")).toHaveTextContent(
      "To save, remove the datasets you can't open.",
    );
  });

  it("shows no such row on a board whose sources all open", () => {
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    expect(
      screen.queryByTestId("leaderboard-editor-hidden-sources"),
    ).toBeNull();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });
});
