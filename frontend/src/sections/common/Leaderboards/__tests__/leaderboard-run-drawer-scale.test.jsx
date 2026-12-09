// The run drawer's metric bars and ranks: a score measured in ms reads on
// the board's own worst-to-best range in its real unit, the slowest run is
// the emptiest bar, and each rank says what it counts.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import LeaderboardRunDrawer from "../LeaderboardRunDrawer";
import { barScale } from "../metricDisplay";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/TagChips", () => ({ default: () => null }));

const accuracy = {
  key: "eval:acc",
  name: "Answer correctness",
  output_type: "pass_fail",
  higher_is_better: true,
};
const latency = {
  key: "eval:lat",
  name: "latency_ms",
  output_type: "score",
  higher_is_better: false,
};
const mk = (i, acc, lat, rank) => ({
  run_id: `r${i}`,
  name: `model-${i} · v${i}`,
  dataset: "Alpha",
  created_at: "2026-11-24T04:08:00Z",
  tags: [],
  rank,
  values:
    lat == null ? { "eval:acc": acc } : { "eval:acc": acc, "eval:lat": lat },
  n: {},
});
const rows = [
  mk(1, 0.9, 800, 1),
  mk(2, 0.8, 1190, 2),
  mk(3, 0.7, 950, 3),
  mk(4, 0.6, null, 4),
  mk(5, 0.5, null, 5),
];
const board = {
  definition: { id: "b", sort: { column: "eval:acc", dir: "desc" } },
  columns: [accuracy, latency],
  rows,
  unranked: [],
};

const openDrawer = (run) => {
  render(<LeaderboardRunDrawer board={board} run={run} onClose={() => {}} />);
  return screen.getByTestId("leaderboard-run-drawer");
};
const fill = (section) =>
  getComputedStyle(within(section).getByTestId("leaderboard-bar").firstChild)
    .width;

afterEach(cleanup);

describe("run drawer latency bar", () => {
  it("draws the axis from the slowest to the fastest run in seconds", () => {
    const drawer = openDrawer(rows[1]);
    const lat = drawer.querySelector("[data-col='eval:lat']");
    expect(lat).toHaveTextContent("1.19 s");
    const scale = within(lat).getByTestId("leaderboard-bar-scale");
    expect(scale).toHaveTextContent("Worst 1.19 s");
    expect(scale).toHaveTextContent("Best 0.80 s");
    expect(scale).not.toHaveTextContent(/\b0 ms\b/);
    expect(scale).not.toHaveTextContent(/\b1 ms\b/);
  });

  it("leaves the slowest run's bar empty and fills the fastest one", () => {
    let lat = openDrawer(rows[1]).querySelector("[data-col='eval:lat']");
    expect(fill(lat)).toBe("0%");
    cleanup();
    lat = openDrawer(rows[0]).querySelector("[data-col='eval:lat']");
    expect(fill(lat)).toBe("100%");
  });

  it("fills a lower-is-better score from its worst end", () => {
    const def = {
      key: "eval:tox",
      output_type: "score",
      higher_is_better: false,
    };
    const low = barScale(def, 0.1, [0.1, 0.8]);
    const high = barScale(def, 0.8, [0.1, 0.8]);
    expect(low.fraction).toBeGreaterThan(high.fraction);
    expect([low.startLabel, low.endLabel]).toEqual(["Worst 1.00", "Best 0.00"]);
  });

  it("keeps a ms score off a 0-1 axis", () => {
    const s = barScale(latency, 1190, [800, 1190, 950]);
    expect(s.fraction).toBe(0);
    expect([s.startLabel, s.endLabel]).toEqual(["Worst 1.19 s", "Best 0.80 s"]);
  });
});

describe("run drawer ranks", () => {
  it("says what each metric rank counts", () => {
    const drawer = openDrawer(rows[1]);
    const acc = drawer.querySelector("[data-col='eval:acc']");
    const lat = drawer.querySelector("[data-col='eval:lat']");
    expect(acc).toHaveTextContent("Rank 2 of 5 scored runs");
    expect(lat).toHaveTextContent("Rank 3 of 3 runs with Latency");
    expect(lat).not.toHaveTextContent(/Rank 3 of 3$/);
  });

  it("marks the header rank with # and names what it ranks by", () => {
    const drawer = openDrawer(rows[1]);
    const badge = within(drawer).getByLabelText(
      "Rank 2 of 5 runs by Answer correctness",
    );
    expect(badge).toHaveTextContent(/^#2$/);
  });

  it("words a single run in the singular", () => {
    const one = { ...board, rows: [rows[0]] };
    render(
      <LeaderboardRunDrawer board={one} run={rows[0]} onClose={() => {}} />,
    );
    const lat = screen
      .getByTestId("leaderboard-run-drawer")
      .querySelector("[data-col='eval:lat']");
    expect(lat).toHaveTextContent("Rank 1 of 1 run with Latency");
  });
});
