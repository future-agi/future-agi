// A board with a dataset the reader cannot open: one phrase names it on the
// board and the editor; removal must be explicit before Save; Remove in
// the editor answers in place with an Undo that brings the notice back.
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
import {
  removedSourcesText,
  unavailableSourcesCopy,
} from "../leaderboardModel";
import { enqueueSnackbar } from "notistack";

const h = vi.hoisted(() => ({
  board: {},
  options: {},
  datasets: {},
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
  useBoardDatasets: () => h.datasets,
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
  h.datasets = { data: [{ id: "dataset", name: "Examples" }] };
});
afterEach(cleanup);

const editor = (count = 1) =>
  render(
    <LeaderboardEditor
      open
      initial={initial}
      unavailableCount={count}
      onClose={vi.fn()}
    />,
  );

describe("one phrase for a dataset the reader cannot open", () => {
  it("is used by the model helpers", () => {
    expect(unavailableSourcesCopy(1).label).toBe("1 dataset you can't open");
    expect(unavailableSourcesCopy(2).label).toBe("2 datasets you can't open");
    expect(removedSourcesText(1)).toBe("Removed 1 dataset you can't open");
    expect(removedSourcesText(3)).toBe("Removed 3 datasets you can't open");
  });

  it("names it on the board banner, the chip and the editor notice", async () => {
    render(<LeaderboardBoard id="board" />);
    const banner = screen.getByTestId("leaderboard-unavailable");
    expect(banner).toHaveTextContent("1 dataset you can't open");
    expect(banner).not.toHaveTextContent("source dataset");
    expect(
      screen.getByTestId("leaderboard-unavailable-chip"),
    ).toHaveTextContent("1 dataset you can't open");
    fireEvent.click(
      within(banner).getByRole("button", { name: "Edit datasets" }),
    );
    const dialog = await screen.findByRole("dialog");
    const notice = within(dialog).getByTestId(
      "leaderboard-editor-hidden-sources",
    );
    expect(notice).toHaveTextContent("1 dataset you can't open");
    expect(notice).toHaveTextContent(
      "Future AGI can't tell whether it was deleted, moved, or isn't shared with you. Its runs aren't ranked.",
    );
    expect(notice).not.toHaveTextContent("source");
  });

  it("shows the board's own name for a dataset while the list loads", async () => {
    h.datasets = { data: undefined, isLoading: true };
    render(<LeaderboardBoard id="board" />);
    fireEvent.click(
      within(screen.getByTestId("leaderboard-unavailable")).getByRole(
        "button",
        { name: "Edit datasets" },
      ),
    );
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("Examples")).toBeInTheDocument();
    expect(within(dialog).queryByText(/Unavailable dataset/)).toBeNull();
  });
});

describe("saving with a dataset the reader cannot open", () => {
  it("requires explicit removal and then saves the readable datasets", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: initial } },
    });
    editor(1);
    expect(screen.getByTestId("leaderboard-create-hint")).toHaveTextContent(
      "To save, remove the dataset you can't open.",
    );
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(h.update.mutateAsync).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(save).toBeEnabled();
    fireEvent.click(save);
    await waitFor(() =>
      expect(h.update.mutateAsync).toHaveBeenCalledWith(
        expect.objectContaining({
          id: "board",
          dataset_ids: ["dataset"],
          updated_at: LOADED,
        }),
      ),
    );
  });

  it("shows the server's reason when the save is refused", async () => {
    h.update.mutateAsync.mockRejectedValueOnce({
      statusCode: 403,
      result:
        "Some of this leaderboard's datasets are not shared with you, so you cannot edit it.",
    });
    editor(1);
    fireEvent.click(screen.getByRole("button", { name: "Remove" }));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(
        "Some of this leaderboard's datasets are not shared with you, so you cannot edit it.",
      ),
    ).toBeInTheDocument();
  });
});

describe("Remove in the editor notice", () => {
  it("answers in place, and its Undo brings the notice back", () => {
    editor(2);
    const notice = screen.getByTestId("leaderboard-editor-hidden-sources");
    expect(notice).toHaveTextContent("2 datasets you can't open");
    fireEvent.click(within(notice).getByRole("button", { name: "Remove" }));
    expect(
      screen.queryByTestId("leaderboard-editor-hidden-sources"),
    ).toBeNull();

    expect(enqueueSnackbar).not.toHaveBeenCalled();
    const removed = screen.getByTestId("leaderboard-editor-removed");
    const undo = within(removed).getByRole("button", { name: "Undo" });
    expect(undo).toHaveFocus();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    fireEvent.click(undo);
    expect(screen.getByRole("button", { name: "Remove" })).toHaveFocus();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(
      screen.getByTestId("leaderboard-editor-hidden-sources"),
    ).toHaveTextContent("2 datasets you can't open");
  });

  it("names what Remove took off in the saved toast", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: initial } },
    });
    editor(1);
    fireEvent.click(
      within(screen.getByTestId("leaderboard-editor-hidden-sources")).getByRole(
        "button",
        { name: "Remove" },
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Leaderboard saved. Removed 1 dataset you can't open.",
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });
});
