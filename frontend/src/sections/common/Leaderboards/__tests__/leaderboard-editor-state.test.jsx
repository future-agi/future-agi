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
const initial = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
  updated_at: LOADED,
};
const columns = [
  { key: "eval:quality", label: "Quality", kind: "eval" },
  {
    key: "ops:latency",
    label: "Latency",
    kind: "system",
    higher_is_better: false,
  },
];
const board = {
  definition: initial,
  datasets: [{ id: "dataset", name: "Examples" }],
  columns,
  rows: [],
  unranked: [],
  matched: 0,
  left_out: { no_value: 0, not_finished: 0 },
  filter_error: null,
  unavailable_dataset_count: 0,
};
const CHANGED =
  "This leaderboard was changed by someone else. Reload it to see the changes, then edit again.";

beforeEach(() => {
  vi.clearAllMocks();
  h.board = { data: board, isLoading: false, isError: false, refetch: vi.fn() };
  h.options = { columns, catalog: [], loading: false };
});
afterEach(cleanup);

describe("leaderboard edits name the version they were made from", () => {
  it("sends the loaded updated_at with an editor save", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: initial } },
    });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={initial} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(h.update.mutateAsync).toHaveBeenCalledWith({
      id: "board",
      name: "Release",
      dataset_ids: ["dataset"],
      columns: [{ key: "eval:quality", label: null }],
      run_filter: "",
      sort: { column: "eval:quality", dir: "desc" },
      updated_at: LOADED,
    });
  });

  it("keeps the draft open and says why when someone else saved first", async () => {
    h.update.mutateAsync.mockRejectedValueOnce({
      status: false,
      result: CHANGED,
      statusCode: 409,
    });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={initial} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(CHANGED)).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("sends the version the draft was opened from, not a later read", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: initial } },
    });
    const onClose = vi.fn();
    const view = render(
      <LeaderboardEditor open initial={initial} onClose={onClose} />,
    );
    // A teammate saves; the board is read again while this draft is open.
    view.rerender(
      <LeaderboardEditor
        open
        initial={{
          ...initial,
          name: "Teammate",
          updated_at: "2026-01-03T00:00:00Z",
        }}
        onClose={onClose}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(h.update.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ name: "Release", updated_at: LOADED }),
    );
  });

  it("keeps a header sort on the screen without saving it", () => {
    // A column sort is display-only: it must not rewrite the board's ranking.
    render(<LeaderboardBoard id="board" />);
    const board = screen.getByTestId("leaderboard-board");
    fireEvent.click(within(board).getByText("Quality"));
    expect(h.update.mutate).not.toHaveBeenCalled();
    expect(h.update.mutateAsync).not.toHaveBeenCalled();
  });
});

describe("an open editor keeps its draft", () => {
  it("does not reset when the board is read again while open", () => {
    const view = render(
      <LeaderboardEditor open initial={initial} onClose={vi.fn()} />,
    );
    const name = () => screen.getByRole("textbox", { name: "Name" });
    fireEvent.change(name(), { target: { value: "Draft name" } });
    view.rerender(
      <LeaderboardEditor
        open
        initial={{ ...initial, name: "Teammate name" }}
        onClose={vi.fn()}
      />,
    );
    expect(name()).toHaveValue("Draft name");
  });

  it("starts from the latest definition when opened again", () => {
    const view = render(
      <LeaderboardEditor open initial={initial} onClose={vi.fn()} />,
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "Draft name" },
    });
    view.rerender(
      <LeaderboardEditor open={false} initial={initial} onClose={vi.fn()} />,
    );
    view.rerender(
      <LeaderboardEditor
        open
        initial={{ ...initial, name: "Teammate name" }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue(
      "Teammate name",
    );
  });
});

describe("editing the column selection", () => {
  it("keeps the custom labels of the columns that stay", async () => {
    const labelled = {
      ...initial,
      columns: [
        { key: "eval:quality", label: "Custom quality" },
        { key: "ops:latency", label: null },
      ],
    };
    h.update.mutateAsync.mockResolvedValueOnce({
      data: { result: { definition: labelled } },
    });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={labelled} onClose={onClose} />);
    const latency = screen.getByRole("button", {
      name: "Latency · lower is better",
    });
    fireEvent.click(within(latency).getByTestId("CancelIcon"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(h.update.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        columns: [{ key: "eval:quality", label: "Custom quality" }],
      }),
    );
  });
});

describe("a failed dataset metrics read", () => {
  it("offers a retry that reads the metrics again", () => {
    h.options = {
      columns: [],
      catalog: [],
      loading: false,
      error: { statusCode: 500, result: "Server unavailable" },
      retry: vi.fn(),
    };
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    expect(
      screen.getByText("Could not load dataset metrics."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Reopen the editor/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Retry dataset metrics" }),
    );
    expect(h.options.retry).toHaveBeenCalledTimes(1);
  });
});
