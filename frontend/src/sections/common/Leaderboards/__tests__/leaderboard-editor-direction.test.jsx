import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import LeaderboardEditor from "../LeaderboardEditor";
import { columnOptions } from "../leaderboardModel";
import { SYSTEM_DEFS } from "../useLeaderboards";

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
const initial = {
  id: "board",
  name: "Release",
  dataset_ids: ["dataset"],
  columns: [{ key: "ops:latency", label: null }],
  run_filter: "",
  sort: { column: "ops:latency", dir: "desc" },
  updated_at: "2026-01-02T03:04:05Z",
};

beforeEach(() => {
  vi.clearAllMocks();
  h.options = { columns, catalog: [], loading: false };
});
afterEach(cleanup);

describe("per-metric ranking direction", () => {
  it("shows the chosen metric's direction as a read-only line, with no Order control", () => {
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    // The board ranks slowest first (a direction kept from the board).
    expect(screen.getByTestId("leaderboard-sort-direction")).toHaveTextContent(
      "Ranked by Latency, slowest first.",
    );
    expect(screen.queryByLabelText("Order")).not.toBeInTheDocument();
  });

  it("keeps a direction chosen on the board while the ranking metric is unchanged", async () => {
    h.update.mutateAsync.mockResolvedValueOnce({ data: { result: {} } });
    const onClose = vi.fn();
    render(<LeaderboardEditor open initial={initial} onClose={onClose} />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(h.update.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({
        sort: { column: "ops:latency", dir: "desc" },
      }),
    );
  });

  it("lists options by their own name with direction and unit", () => {
    render(<LeaderboardEditor open initial={initial} onClose={vi.fn()} />);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Rank by" }));
    expect(screen.getByText("Answer correctness")).toBeInTheDocument();
    expect(screen.getByText("↑ better · pass rate, %")).toBeInTheDocument();
    expect(screen.getByText("↓ better · in ms")).toBeInTheDocument();
  });
});

describe("direction on each chosen eval", () => {
  const mixed = {
    ...initial,
    columns: [
      { key: "eval:answer_correctness", label: null },
      { key: "ops:latency", label: null },
    ],
    sort: { column: "eval:answer_correctness", dir: "desc" },
  };

  it("names each chip's own direction", () => {
    render(<LeaderboardEditor open initial={mixed} onClose={vi.fn()} />);
    const chips = screen.getAllByTestId("leaderboard-rank-chip");
    expect(chips[0]).toHaveTextContent("Answer correctness · higher is better");
    expect(chips[1]).toHaveTextContent("Latency · lower is better");
  });

  it("words the ranking hint for the ranking eval, and follows a new one", () => {
    render(<LeaderboardEditor open initial={mixed} onClose={vi.fn()} />);
    const hint = () => screen.getByTestId("leaderboard-sort-direction");
    expect(hint()).toHaveTextContent(
      "Ranked by Answer correctness, highest first. Click a chip to rank by it instead.",
    );
    fireEvent.click(screen.getAllByTestId("leaderboard-rank-chip")[1]);
    expect(hint()).toHaveTextContent(
      "Ranked by Latency, fastest first. Click a chip to rank by it instead.",
    );
  });
});

describe("system metric definitions", () => {
  it("declare their units and keep them in the column options", () => {
    const cols = columnOptions([SYSTEM_DEFS]);
    expect(Object.fromEntries(cols.map((c) => [c.key, c.unit]))).toEqual({
      "ops:cost": "USD",
      "ops:latency": "ms",
      "ops:tokens": "tokens",
    });
  });
});
