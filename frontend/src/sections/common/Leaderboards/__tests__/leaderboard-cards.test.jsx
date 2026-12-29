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

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const setViewport = (width) => {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: Boolean(max) && width <= Number(max[1]),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    };
  };
};

const columns = [
  {
    key: "eval:acc",
    name: "Accuracy",
    output_type: "pass_fail",
    higher_is_better: true,
  },
  { key: "ops:latency", name: "Latency", unit: "ms", higher_is_better: false },
];
const mk = (i, name, values, rank) => ({
  run_id: `r${i}`,
  label: `#${i}`,
  name,
  dataset_id: "d",
  dataset: "D",
  rank,
  values,
  n: {},
});
const board = {
  definition: { id: "b", sort: { column: "eval:acc", dir: "desc" } },
  datasets: [{ id: "d", name: "D" }],
  columns,
  rows: [
    mk(1, "gpt-4o · concise-v2", { "eval:acc": 0.9, "ops:latency": 800 }, 1),
    mk(2, "claude · long", { "eval:acc": 0.5, "ops:latency": 400 }, 2),
  ],
  unranked: [
    mk(3, "llama · x", { "ops:latency": 900 }, null),
    mk(4, "m · y", {}, null),
  ],
};

beforeEach(() => setViewport(375));
afterEach(() => {
  cleanup();
  // The display sort lives in the URL; start each test in ranking order.
  window.history.replaceState(null, "", "/");
});

describe("phone leaderboard cards", () => {
  it("shows ranked cards instead of a table, rank number first", () => {
    render(<LeaderboardTable board={board} />);
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    const cards = screen.getAllByTestId("leaderboard-card");
    expect(cards).toHaveLength(2);
    expect(within(cards[0]).getByText("gpt-4o")).toBeInTheDocument();
    expect(within(cards[0]).getByText("concise-v2")).toBeInTheDocument();
    expect(within(cards[0]).queryByTestId("leaderboard-medal")).toBeNull();
    expect(within(cards[0]).getByLabelText("Rank 1")).toBeInTheDocument();
    expect(within(cards[1]).getByLabelText("Rank 2")).toBeInTheDocument();
  });

  it("puts the sorted metric first and highlights it", () => {
    render(
      <LeaderboardTable
        board={{
          ...board,
          definition: { id: "b", sort: { column: "ops:latency", dir: "asc" } },
        }}
      />,
    );
    const card = screen.getAllByTestId("leaderboard-card")[0];
    const first = card.querySelector("[data-col]");
    expect(first).toHaveAttribute("data-col", "ops:latency");
    expect(first).toHaveAttribute("data-sorted", "true");
    expect(within(card).getAllByTestId("leaderboard-bar").length).toBe(2);
  });

  it("labels the sorted chip with the direction and opens the sort sheet", () => {
    render(<LeaderboardTable board={board} />);
    fireEvent.click(screen.getByTestId("leaderboard-sort-chip"));
    expect(
      screen.getByText("Sorted by Accuracy, highest first"),
    ).toBeInTheDocument();
    const sheet = screen.getByTestId("leaderboard-sort-sheet");
    fireEvent.click(
      within(sheet)
        .getAllByTestId("leaderboard-sort-option")
        .find(
          (o) => o.dataset.column === "ops:latency" && o.dataset.dir === "asc",
        ),
    );
    expect(screen.getByTestId("leaderboard-sort-chip")).toHaveTextContent(
      "Sorted by Latency, fastest first",
    );
  });

  it("shows the not ranked group as a labelled divider", () => {
    render(<LeaderboardTable board={board} />);
    expect(
      screen.getByTestId("leaderboard-unranked-divider"),
    ).toHaveTextContent("No Accuracy data (2)");
    expect(screen.getAllByTestId("leaderboard-card-unranked")).toHaveLength(2);
  });

  it("keeps the table on a wide screen", () => {
    setViewport(1280);
    render(<LeaderboardTable board={board} />);
    expect(screen.getByRole("table")).toBeInTheDocument();
    expect(screen.queryByTestId("leaderboard-cards")).not.toBeInTheDocument();
  });
});
