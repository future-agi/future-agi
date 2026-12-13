import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import LeaderboardTable from "../LeaderboardTable";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({
  default: () => null,
}));

const columns = [
  {
    key: "eval:help",
    name: "Helpfulness",
    output_type: "score",
    higher_is_better: true,
  },
  { key: "ops:latency", name: "Latency", unit: "ms", higher_is_better: false },
];
const mk = (i, name, values, rank) => ({
  run_id: `r${i}`,
  label: `#${i}`,
  name,
  dataset_id: "d",
  dataset: "Alpha",
  created_at: new Date().toISOString(),
  tags: [],
  rank,
  values,
  n: {},
});
const board = {
  definition: { id: "b", sort: { column: "eval:help", dir: "desc" } },
  datasets: [{ id: "d", name: "Alpha" }],
  columns,
  rows: [
    mk(1, "gpt-4o · a", { "eval:help": 0.9, "ops:latency": 800 }, 1),
    mk(2, "claude · b", { "eval:help": 0.8, "ops:latency": 400 }, 2),
    mk(3, "llama · c", { "eval:help": 0.67, "ops:latency": 300 }, 3),
  ],
  unranked: [],
};

const setPhone = (phone) => {
  window.matchMedia = (query) => ({
    matches: phone,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  });
};
beforeEach(() => setPhone(false));
afterEach(() => {
  cleanup();
  // The display sort lives in the URL; start each test in ranking order.
  window.history.replaceState(null, "", "/");
});

const rowOrder = (testId) =>
  screen.getAllByTestId(testId).map((el) => el.dataset.runId);
const rankOf = (testId, runId) => {
  const el = screen
    .getAllByTestId(testId)
    .find((e) => e.dataset.runId === runId);
  return within(el)
    .getByLabelText(/^Rank \d/)
    .getAttribute("aria-label");
};

describe("a column sort is display-only", () => {
  it("reorders rows by a non-ranking metric and keeps true ranks and the medal", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Latency"));
    expect(rowOrder("leaderboard-row")).toEqual(["r3", "r2", "r1"]);
    expect(rankOf("leaderboard-row", "r3")).toMatch(/^Rank 3$/);
    expect(rankOf("leaderboard-row", "r1")).toMatch(/^Rank 1$/);
    // The best-value marker follows each column's values, not the sort.
    const bestCells = [
      ...document.querySelectorAll("td[data-best='true']"),
    ].map((td) => `${td.closest("tr").dataset.runId}:${td.dataset.col}`);
    expect(bestCells.sort()).toEqual(["r1:eval:help", "r3:ops:latency"]);
  });

  it("sorting the ranking metric ascending still leaves rank 1 on the best run", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Helpfulness"));
    expect(rowOrder("leaderboard-row")).toEqual(["r3", "r2", "r1"]);
    expect(rankOf("leaderboard-row", "r3")).toMatch(/^Rank 3$/);
    expect(rankOf("leaderboard-row", "r1")).toMatch(/^Rank 1$/);
  });

  it("phone cards keep ranks when the sort sheet reorders them", () => {
    setPhone(true);
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByTestId("leaderboard-sort-chip"));
    const sheet = screen.getByTestId("leaderboard-sort-sheet");
    fireEvent.click(
      within(sheet)
        .getAllByTestId("leaderboard-sort-option")
        .find(
          (o) => o.dataset.column === "eval:help" && o.dataset.dir === "asc",
        ),
    );
    expect(rowOrder("leaderboard-card")).toEqual(["r3", "r2", "r1"]);
    expect(rankOf("leaderboard-card", "r1")).toMatch(/^Rank 1$/);
    expect(screen.getByTestId("leaderboard-sort-chip")).toHaveTextContent(
      "Sorted by Helpfulness, lowest first",
    );
  });

  it("labels each sort option with what it does", () => {
    setPhone(true);
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByTestId("leaderboard-sort-chip"));
    const sheet = screen.getByTestId("leaderboard-sort-sheet");
    // A score reads highest/lowest first; a time reads fastest/slowest first.
    expect(within(sheet).getAllByText(/Highest first/)).toHaveLength(1);
    expect(within(sheet).getAllByText(/Lowest first/)).toHaveLength(1);
    expect(within(sheet).getAllByText(/Fastest first/)).toHaveLength(1);
    expect(within(sheet).getAllByText(/Slowest first/)).toHaveLength(1);
  });
});

describe("the run drawer ranks", () => {
  it("shows the ranking rank in the header and per-eval ranks over runs scored on each", () => {
    const run = {
      ...board.rows[1],
    };
    const withUnranked = {
      ...board,
      unranked: [mk(4, "m · d", { "ops:latency": 100 }, null)],
    };
    render(
      <LeaderboardRunDrawer
        board={withUnranked}
        run={run}
        onClose={() => {}}
      />,
    );
    const drawer = screen.getByTestId("leaderboard-run-drawer");
    expect(within(drawer).getByLabelText(/^Rank 2/)).toBeInTheDocument();
    const help = drawer.querySelector("[data-col='eval:help']");
    expect(help).toHaveTextContent("Rank 2 of 3");
    const lat = drawer.querySelector("[data-col='ops:latency']");
    expect(lat).toHaveTextContent("Rank 3 of 4");
  });
});
