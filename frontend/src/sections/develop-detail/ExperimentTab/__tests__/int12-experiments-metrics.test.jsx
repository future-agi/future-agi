// The Experiments tab's headline columns read in plain words, the group's
// Best row lines up under its numbers and tells its sample size on hover,
// and the best value carries the same star marker as the leaderboards.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { columnCatalog, HEADLINE_TIP } from "../leaderboardColumns";
import { withGroupBest } from "../numbersLoading";
import { BestMark } from "../LeaderboardSummaryCells";
import { LeaderboardLegend } from "../LeaderboardFooter";
import gridSource from "../LeaderboardGrid.jsx?raw";
import cardsSource from "../ExperimentRunCards.jsx?raw";

afterEach(cleanup);

const label = (id) => columnCatalog([], []).find((c) => c.id === id);

describe("the Experiments tab's headline column names", () => {
  it("say Success rate and Median time, and price per row", () => {
    expect(label("success_rate").label).toBe("Success rate");
    expect(label("latency_p50").label).toBe("Median time");
    expect(label("cost_per_task").label).toBe("Model cost per row");
  });

  it("explain each column in one plain sentence", () => {
    for (const id of ["success_rate", "cost_per_task", "latency_p50"]) {
      const tip = HEADLINE_TIP[id];
      expect(typeof tip).toBe("string");
      expect(tip).toMatch(/\.$/);
      // one sentence: no full stop before the last character
      expect(tip.slice(0, -1)).not.toMatch(/\.\s/);
      expect(tip).not.toMatch(/pass@1|p50|\btask/i);
      expect(label(id).description).toBe(tip);
    }
  });

  it("are the header tips of the grid", () => {
    expect(gridSource).toContain("tip: HEADLINE_TIP.success_rate");
    expect(gridSource).toContain("tip: HEADLINE_TIP.cost_per_task");
    expect(gridSource).toContain("tip: HEADLINE_TIP.latency_p50");
  });

  it("are the same on the phone cards", () => {
    expect(cardsSource).not.toContain("Success (pass@1)");
    expect(cardsSource).not.toContain("Time (p50)");
    expect(cardsSource).toContain('label: "Success rate"');
    expect(cardsSource).toContain('label: "Median time"');
  });
});

describe("the group row's Best value", () => {
  const Cell = () => null;
  const Wrapped = withGroupBest(Cell, {
    valueOf: (r) => r.score,
    pick: "max",
    format: (v) => `${v.toFixed(1)}%`,
    sampleOf: (run) => `${run.countedTries} counted tries`,
  });
  const base = {
    status: "Completed",
    listed: true,
    trials: 1,
    progress: { done: 20, total: 20 },
  };
  const runs = [
    { ...base, run_id: "a", label: "#1", score: 80, countedTries: 15 },
    { ...base, run_id: "b", label: "#2", score: 95, countedTries: 18 },
    { ...base, run_id: "c", label: "#3", score: 70, countedTries: 16 },
  ];
  const groupNode = {
    group: true,
    allLeafChildren: runs.map((data) => ({ data })),
  };

  it("fills its cell and sits at the right edge, under the column's numbers", () => {
    render(<Wrapped context={{}} data={null} node={groupNode} />);
    const cell = screen.getByTestId("group-best");
    const style = window.getComputedStyle(cell);
    expect(style.width).toBe("100%");
    expect(style.justifyContent).toBe("flex-end");
  });

  it("shows the run and its sample size when hovered", async () => {
    render(<Wrapped context={{}} data={null} node={groupNode} />);
    await userEvent.hover(screen.getByText("95.0%"));
    await waitFor(() =>
      expect(screen.getByRole("tooltip")).toHaveTextContent(
        "Best of 3 runs: #2 at 95.0%, over 18 counted tries",
      ),
    );
  });
});

describe("the best-value marker", () => {
  it("is the leaderboards' star, not a medal, on a run row", () => {
    render(<BestMark run={{ run_id: "a", label: "#1" }} iconOnly />);
    expect(screen.getByTestId("leaderboard-best-marker")).toBeInTheDocument();
  });

  it("is the leaderboards' star in the legend, without the word Medal", () => {
    render(<LeaderboardLegend />);
    const legend = screen.getByTestId("lb-legend");
    expect(
      legend.querySelector('[data-testid="leaderboard-best-marker"]'),
    ).not.toBeNull();
    expect(legend).not.toHaveTextContent(/medal/i);
  });

  it("is the leaderboards' star on the phone cards", () => {
    expect(cardsSource).not.toContain("mdi:medal");
  });
});
