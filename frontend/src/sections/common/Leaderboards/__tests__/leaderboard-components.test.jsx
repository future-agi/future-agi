import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import LeaderboardEditor from "../LeaderboardEditor";
import LeaderboardTable from "../LeaderboardTable";
import LeaderboardsList from "../LeaderboardsList";

const h = vi.hoisted(() => ({
  datasets: {},
  list: {},
  create: { mutateAsync: vi.fn() },
  update: { mutateAsync: vi.fn() },
  retry: vi.fn(),
}));
vi.mock("../useLeaderboards", () => ({
  useBoardDatasets: () => h.datasets,
  useLeaderboardsList: () => h.list,
  useBoardLeader: () => ({ isLoading: true }),
  useBoardOptions: () => ({
    columns: [{ key: "eval:quality", label: "Quality", kind: "eval" }],
    catalog: [],
    loading: false,
  }),
  useCreateLeaderboard: () => h.create,
  useUpdateLeaderboard: () => h.update,
  boardErrorOf: (error) => ({ message: error.message, errors: {} }),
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

const initial = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "eval:quality", label: null }],
  run_filter: "",
  sort: { column: "eval:quality", dir: "desc" },
};
const row = {
  run_id: "run",
  experiment_id: null,
  dataset_id: "dataset",
  dataset: "Examples",
  label: "#1",
  name: "Candidate",
  rank: 1,
  values: { "eval:quality": 0.5 },
  n: { "eval:quality": 2 },
};
const board = {
  definition: initial,
  columns: [
    {
      key: "eval:quality",
      label: "Quality",
      kind: "eval",
      output_type: "score",
    },
    { key: "ops:latency", label: "Latency", higher_is_better: false },
  ],
  rows: [row],
  unranked: [],
};
beforeEach(() => {
  vi.clearAllMocks();
  h.datasets = {
    data: [{ id: "dataset", name: "Examples" }],
    refetch: h.retry,
  };
  h.list = { data: [], isLoading: false };
  h.create.isPending = false;
  h.update.isPending = false;
});
afterEach(() => {
  cleanup();
  // The display sort lives in the URL; start each test in ranking order.
  window.history.replaceState(null, "", "/");
});

describe("leaderboard component contracts", () => {
  it("announces a pending list instead of showing an empty table", () => {
    h.list = { isLoading: true };
    render(<LeaderboardsList />);
    expect(
      screen.getByRole("progressbar", { name: "Loading leaderboards" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("No leaderboard yet")).not.toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("keeps a dataset read failure visible and offers a retry", () => {
    h.datasets = {
      isError: true,
      error: new Error("Read failed"),
      refetch: h.retry,
    };
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    expect(screen.getByText("Could not load datasets.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry datasets" }));
    expect(h.retry).toHaveBeenCalledTimes(1);
    expect(h.update.mutateAsync).not.toHaveBeenCalled();
  });

  it("does not offer save while datasets are loading", () => {
    h.datasets = { isLoading: true };
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.queryByText(/Unknown dataset/)).not.toBeInTheDocument();
  });

  it("submits the exact definition and closes after persistence", async () => {
    const onClose = vi.fn();
    const onSaved = vi.fn();
    const saved = { definition: initial };
    h.update.mutateAsync.mockResolvedValueOnce({ data: { result: saved } });
    render(
      <LeaderboardEditor
        open
        initial={initial}
        onClose={onClose}
        onSaved={onSaved}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.update.mutateAsync).toHaveBeenCalledWith(initial);
    await vi.waitFor(() => expect(onSaved).toHaveBeenCalledWith(saved));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("opens a dataset comparison for a run without an experiment", () => {
    render(<LeaderboardTable board={board} />);
    expect(screen.getByRole("link", { name: "Candidate" })).toHaveAttribute(
      "href",
      "/dashboard/develop/dataset/compare/data?runs=run",
    );
    expect(screen.getByText("0.50")).toBeInTheDocument();
    expect(screen.getByTestId("leaderboard-header-n")).toHaveTextContent(
      "n = 2",
    );
  });

  it("keeps experiment run links for experiment-backed rows", () => {
    render(
      <LeaderboardTable
        board={{ ...board, rows: [{ ...row, experiment_id: "experiment" }] }}
      />,
    );
    expect(screen.getByRole("link", { name: "Candidate" })).toHaveAttribute(
      "href",
      "/dashboard/develop/experiment/experiment/data?baseline=run",
    );
  });

  it("starts an inactive lower-is-better column in ascending order", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Latency"));
    expect(screen.getByText("Latency").closest("th")).toHaveAttribute(
      "aria-sort",
      "ascending",
    );
  });

  it("toggles the active column direction", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Quality"));
    expect(screen.getByText("Quality").closest("th")).toHaveAttribute(
      "aria-sort",
      "ascending",
    );
  });
});
