// Round 7: a real Try again button, best-value stars on the phone cards, one
// best-value marker everywhere, plain direction words, an actions menu on list rows.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import LeaderboardTable from "../LeaderboardTable";
import LeaderboardLeader from "../LeaderboardLeader";
import LeaderboardsList from "../LeaderboardsList";
import { columnCaption, directionWords } from "../metricDisplay";

const h = vi.hoisted(() => ({ list: {}, leader: {} }));
vi.mock("../useLeaderboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useLeaderboardsList: () => h.list,
  useBoardLeader: () => h.leader,
  useBoardDatasets: () => ({ data: [] }),
  useCreateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useUpdateLeaderboard: () => ({ mutateAsync: vi.fn() }),
  useBoardOptions: () => ({ columns: [], catalog: [], loading: false }),
}));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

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
    key: "acc",
    name: "Accuracy",
    output_type: "pass_fail",
    higher_is_better: true,
  },
  { key: "lat", name: "Latency", unit: "ms", higher_is_better: false },
];
const run = (i, values, rank) => ({
  run_id: `r${i}`,
  label: `#${i}`,
  name: `model-${i} · p`,
  dataset_id: "d",
  dataset: "D",
  rank,
  values,
  n: {},
});
const board = {
  definition: { id: "b", sort: { column: "acc", dir: "desc" } },
  datasets: [{ id: "d", name: "D" }],
  columns,
  rows: [run(1, { acc: 0.9, lat: 800 }, 1), run(2, { acc: 0.5, lat: 400 }, 2)],
  unranked: [],
};

afterEach(cleanup);

describe("phone cards", () => {
  it("star each metric's best value, using the same marker as the table", () => {
    setViewport(390);
    render(<LeaderboardTable board={board} />);
    const cards = screen.getAllByTestId("leaderboard-card");
    const acc = within(cards[0]).getByText("90.0%").closest("[data-col]");
    expect(
      within(acc).getByTestId("leaderboard-best-marker"),
    ).toBeInTheDocument();
    const lat = within(cards[1]).getByText("400 ms").closest("[data-col]");
    expect(
      within(lat).getByTestId("leaderboard-best-marker"),
    ).toBeInTheDocument();
    const notBest = within(cards[0]).getByText("800 ms").closest("[data-col]");
    expect(within(notBest).queryByTestId("leaderboard-best-marker")).toBeNull();
  });

  it("gives every metric row the same inset, ranking band included", () => {
    setViewport(390);
    render(<LeaderboardTable board={board} />);
    const rows = screen
      .getAllByTestId("leaderboard-card")[0]
      .querySelectorAll("[data-col]");
    const insets = [...rows].map((r) => getComputedStyle(r).marginLeft);
    expect(new Set(insets).size).toBe(1);
    expect(insets[0]).not.toBe("0px");
  });
});

describe("direction words", () => {
  it("say Higher is better and Lower is better, with no unit jargon", () => {
    expect(directionWords(columns[0])).toBe("Higher is better");
    expect(directionWords(columns[1])).toBe("Lower is better");
    expect(columnCaption(columns[1])).toBe("Lower is better");
    expect(columnCaption({ key: "x" })).toBe("");
  });
});

describe("one best marker", () => {
  it("is the list leader's glyph too", () => {
    h.leader = {
      isLoading: false,
      data: {
        leader: run(1, { acc: 0.9 }, 1),
        columns,
        definition: { sort: { column: "acc" } },
      },
    };
    render(<LeaderboardLeader board={{ id: "b", sort: { column: "acc" } }} />);
    expect(screen.getByTestId("leaderboard-best-marker")).toBeInTheDocument();
  });
});

describe("leaderboards list", () => {
  it("makes Try again an outlined button", () => {
    setViewport(1280);
    h.list = {
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("x"),
      refetch: vi.fn(),
    };
    render(<LeaderboardsList />);
    const button = screen.getByRole("button", { name: "Try again" });
    expect(button.className).toMatch(/MuiButton-outlined/);
  });

  it("ends each row with its actions menu", () => {
    setViewport(1280);
    h.leader = { isLoading: false, data: null };
    h.list = {
      data: [
        { id: "b1", name: "Release", columns: [], datasets: [], row_count: 2 },
      ],
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    };
    render(<LeaderboardsList />);
    const row = screen.getByTestId("leaderboards-list-row");
    expect(
      within(row).getByRole("button", { name: "Release actions" }),
    ).toBeInTheDocument();
  });
});
