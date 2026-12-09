// The editor's Rank by field and its save feedback: Rank by is disabled with
// the reason until a dataset is chosen, its help is one plain sentence, and
// saving an edit says "Saving…" and then "Leaderboard saved".
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import LeaderboardEditor from "../LeaderboardEditor";

const h = vi.hoisted(() => ({
  options: {},
  update: { mutateAsync: vi.fn(), isPending: false },
  create: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useUpdateLeaderboard: () => h.update,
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

const columns = [
  {
    key: "eval:answer_correctness",
    name: "Answer correctness",
    kind: "eval",
    output_type: "pass_fail",
    higher_is_better: true,
  },
  {
    key: "ops:latency",
    name: "Latency",
    unit: "ms",
    kind: "system",
    higher_is_better: false,
  },
];
const board = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [
    { key: "eval:answer_correctness", label: null },
    { key: "ops:latency", label: null },
  ],
  run_filter: "",
  sort: { column: "eval:answer_correctness", dir: "desc" },
  updated_at: "2026-01-02T03:04:05Z",
};
const rankBy = () => screen.getByRole("combobox", { name: "Rank by" });

beforeEach(() => {
  vi.clearAllMocks();
  h.options = { columns, catalog: [], loading: false };
  h.update.isPending = false;
  h.create.isPending = false;
});
afterEach(cleanup);

describe("Rank by before a dataset is chosen", () => {
  it("is disabled and says why", () => {
    render(<LeaderboardEditor open onClose={vi.fn()} />);
    expect(rankBy()).toBeDisabled();
    expect(screen.getByTestId("leaderboard-rank-help")).toHaveTextContent(
      "Pick a dataset first to see its evals",
    );
  });

  it("is enabled once a dataset is chosen", () => {
    render(
      <LeaderboardEditor
        open
        onClose={vi.fn()}
        initial={{ ...board, id: undefined, columns: [], sort: null }}
      />,
    );
    expect(rankBy()).not.toBeDisabled();
    expect(screen.getByTestId("leaderboard-rank-help")).toHaveTextContent(
      "The first eval you pick ranks the board",
    );
  });
});

describe("Rank by help", () => {
  it("is one plain sentence naming the ranking eval and its order", () => {
    render(<LeaderboardEditor open initial={board} onClose={vi.fn()} />);
    const help = screen.getByTestId("leaderboard-sort-direction");
    expect(help.textContent).toBe(
      "Ranked by Answer correctness, highest first. Click a chip to rank by it instead.",
    );
    expect(screen.queryByText(/Higher is better — ranks/)).toBeNull();
    expect(screen.queryByText(/click another to rank by it/)).toBeNull();
    expect(screen.queryByText(/^Ranking by /)).toBeNull();
  });

  it("drops the chip hint when only one eval is chosen", () => {
    render(
      <LeaderboardEditor
        open
        initial={{
          ...board,
          columns: [{ key: "eval:answer_correctness", label: null }],
        }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByTestId("leaderboard-sort-direction").textContent).toBe(
      "Ranked by Answer correctness, highest first.",
    );
  });
});

describe("saving an edit", () => {
  it("says Saving… on the button while the save runs", () => {
    h.update.isPending = true;
    render(<LeaderboardEditor open initial={board} onClose={vi.fn()} />);
    const button = screen.getByRole("button", { name: "Saving…" });
    expect(button).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("closes the dialog and shows a Leaderboard saved toast", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({ data: { result: {} } });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={board} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Leaderboard saved",
      expect.objectContaining({ variant: "success" }),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Leaderboard updated",
      expect.anything(),
    );
  });

  it("says Creating… on the button while a new board is created", () => {
    h.create.isPending = true;
    render(
      <LeaderboardEditor
        open
        initial={{ ...board, id: undefined }}
        onClose={vi.fn()}
      />,
    );
    expect(screen.getByRole("button", { name: "Creating…" })).toBeDisabled();
  });
});
