// A display sort other than the ranking: the desktop line that names it and
// what # means, the URL that keeps it on reload, one unit per column, and the
// phone sort sheet's Cancel.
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
import LeaderboardTable from "../LeaderboardTable";
import { columnValueFormatter } from "../metricDisplay";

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
    mk(1, "gpt-4o · a", { "eval:help": 0.9, "ops:latency": 1190 }, 1),
    mk(2, "claude · b", { "eval:help": 0.8, "ops:latency": 940 }, 2),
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
const search = () => new URLSearchParams(window.location.search);
const rowOrder = () =>
  screen.getAllByTestId("leaderboard-row").map((el) => el.dataset.runId);

beforeEach(() => {
  setPhone(false);
  window.history.replaceState(null, "", "/");
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, "", "/");
});

describe("sorted by another column at 1440", () => {
  it("shows no sort line while the rows are in ranking order", () => {
    render(<LeaderboardTable board={board} />);
    expect(screen.queryByTestId("leaderboard-sort-line")).toBeNull();
  });

  it("names the sort, says what # means and resets it", async () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Latency"));
    const line = screen.getByTestId("leaderboard-sort-line");
    expect(line).toHaveTextContent(
      "Sorted by Latency, fastest first · # is rank by Helpfulness · Reset sort",
    );
    expect(rowOrder()).toEqual(["r3", "r2", "r1"]);
    fireEvent.click(within(line).getByRole("button", { name: "Reset sort" }));
    await waitFor(() =>
      expect(screen.queryByTestId("leaderboard-sort-line")).toBeNull(),
    );
    expect(rowOrder()).toEqual(["r1", "r2", "r3"]);
    expect(search().get("sort")).toBeNull();
    expect(search().get("dir")).toBeNull();
  });

  it("names the ranking metric's own reversed order", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Helpfulness"));
    expect(screen.getByTestId("leaderboard-sort-line")).toHaveTextContent(
      "Sorted by Helpfulness, lowest first · # is rank by Helpfulness",
    );
  });
});

describe("the sort in the URL", () => {
  it("writes the sort to the URL", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByText("Latency"));
    expect(search().get("sort")).toBe("ops:latency");
    expect(search().get("dir")).toBe("asc");
  });

  it("keeps the sort after a reload", () => {
    window.history.replaceState(null, "", "/?sort=ops:latency&dir=asc");
    render(<LeaderboardTable board={board} />);
    expect(rowOrder()).toEqual(["r3", "r2", "r1"]);
    expect(screen.getByText("Latency").closest("th")).toHaveAttribute(
      "aria-sort",
      "ascending",
    );
    expect(screen.getByTestId("leaderboard-sort-line")).toHaveTextContent(
      "Sorted by Latency, fastest first",
    );
  });

  it("ignores a sort for a column the board does not have", () => {
    window.history.replaceState(null, "", "/?sort=eval:gone&dir=asc");
    render(<LeaderboardTable board={board} />);
    expect(rowOrder()).toEqual(["r1", "r2", "r3"]);
    expect(screen.queryByTestId("leaderboard-sort-line")).toBeNull();
  });
});

describe("one unit per column", () => {
  it("writes every latency in seconds once one value reaches a second", () => {
    render(<LeaderboardTable board={board} />);
    const texts = screen
      .getAllByTestId("leaderboard-row")
      .map((r) => r.querySelector("[data-col='ops:latency'] p").textContent);
    expect(texts).toEqual(["1.19 s", "0.94 s", "0.30 s"]);
    texts.forEach((t) => expect(t).not.toMatch(/ms$/));
  });

  it("keeps a column under a second in ms", () => {
    const format = columnValueFormatter(columns[1], [800, 400, 999.4]);
    expect([800, 400, 999.4].map(format)).toEqual([
      "800 ms",
      "400 ms",
      "999 ms",
    ]);
  });

  it("uses the same unit on the phone cards", () => {
    setPhone(true);
    render(<LeaderboardTable board={board} />);
    const card = screen
      .getAllByTestId("leaderboard-card")
      .find((c) => c.dataset.runId === "r2");
    expect(card.querySelector("[data-col='ops:latency']")).toHaveTextContent(
      "0.94 s",
    );
    expect(
      card.querySelector("[data-col='ops:latency']"),
    ).not.toHaveTextContent("940 ms");
  });
});

describe("the phone sort sheet", () => {
  it("has a Cancel that closes it without changing the sort", async () => {
    setPhone(true);
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByTestId("leaderboard-sort-chip"));
    const sheet = screen.getByTestId("leaderboard-sort-sheet");
    fireEvent.click(within(sheet).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByTestId("leaderboard-sort-sheet")).toBeNull(),
    );
    expect(screen.getByTestId("leaderboard-sort-chip")).toHaveTextContent(
      "Sorted by Helpfulness, highest first",
    );
  });
});
