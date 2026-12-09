// Dataset screens round 9: phone run cards lead with the name and a status
// badge, "Not scored yet" instead of a bare dash, a header that does not move
// between loading and settled, and no medal legend without a value.
import React from "react";
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import ExperimentRunCards, { anyHeadlineValue } from "../ExperimentRunCards";
import { LeaderboardGridWithLoadingLine } from "../numbersLoading";

vi.mock("src/sections/common/RunSources/SourceLogo", () => ({
  default: () => null,
}));

const run = (n, extra = {}) => ({
  run_id: `run-${n}`,
  dataset_id: "d",
  experiment_id: `exp-${n}`,
  experiment_name: `nightly ${n}`,
  ordinal: n,
  label: `#${n}`,
  name: `#${n}`,
  status: "completed",
  kind: "execution",
  config: { kind: "upload" },
  success_rate: { passed: 3, total: 4 },
  progress: { done: 4, total: 4 },
  metrics: { cost_usd: 0.4, latency_p50_s: 1.5, aggregates: {} },
  ...extra,
});
const unscored = (n, status) =>
  run(n, {
    status,
    success_rate: null,
    progress: { done: 0, total: 4 },
    metrics: { aggregates: {} },
  });

const mount = (runs, context = null) =>
  render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter>
        <ExperimentRunCards runs={runs} context={context} onOpenRow={vi.fn()} />
      </MemoryRouter>
    </ThemeProvider>,
  );
afterEach(cleanup);

describe("phone run cards lead with the name and a status badge", () => {
  it.each([
    ["queued", "Queued"],
    ["running", "Running"],
    ["completed", "Done"],
  ])("a %s run shows the %s badge after its name", (status, word) => {
    mount([status === "completed" ? run(1) : unscored(1, status)]);
    const card = screen.getByTestId("experiment-run-card");
    const badge = within(card).getByTestId("run-card-status");
    expect(badge).toHaveTextContent(word);
    const title = within(card).getByText("nightly 1");
    expect(
      title.compareDocumentPosition(badge) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("shows progress next to a running badge", () => {
    mount([
      {
        ...unscored(1, "running"),
        progress: { done: 2, total: 4 },
      },
    ]);
    expect(screen.getByTestId("run-card-status")).toHaveTextContent("2/4");
  });

  it("draws no spinner glyph image on the card", () => {
    mount([unscored(1, "running")]);
    const card = screen.getByTestId("experiment-run-card");
    expect(card.querySelector("img[src*='ic_queued_header']")).toBeNull();
  });

  it("says Not scored yet for a run with no result", () => {
    mount([unscored(1, "queued")]);
    expect(
      within(screen.getByTestId("experiment-run-card")).getByText(
        "Not scored yet",
      ),
    ).toBeTruthy();
  });
});

describe("the loading line keeps the table where it is", () => {
  const mountLine = (loading) =>
    render(
      <LeaderboardGridWithLoadingLine loading={loading}>
        <div data-testid="grid" />
      </LeaderboardGridWithLoadingLine>,
    );

  it("reserves the line's height when nothing is loading", () => {
    mountLine(false);
    const slot = screen.getByTestId("lb-loading-slot");
    expect(slot.nextElementSibling).toBe(screen.getByTestId("grid"));
    expect(parseInt(getComputedStyle(slot).minHeight, 10)).toBeGreaterThan(0);
    expect(screen.queryByText("Loading runs…")).toBeNull();
  });

  it("holds the same slot height while loading, in body-small secondary text", () => {
    const settled = mountLine(false);
    const settledHeight = getComputedStyle(
      screen.getByTestId("lb-loading-slot"),
    ).minHeight;
    settled.unmount();
    mountLine(true);
    expect(
      getComputedStyle(screen.getByTestId("lb-loading-slot")).minHeight,
    ).toBe(settledHeight);
    expect(screen.getByTestId("lb-loading-line-top")).toHaveTextContent(
      "Loading runs…",
    );
  });
});

describe("the medal legend needs a value to explain", () => {
  it("is false for runs with no result, true once one has a value", () => {
    expect(
      anyHeadlineValue([unscored(1, "queued"), unscored(2, "queued")]),
    ).toBe(false);
    expect(anyHeadlineValue([run(1), unscored(2, "queued")])).toBe(true);
  });

  it("the grid slot draws the legend only when asked", () => {
    render(
      <LeaderboardGridWithLoadingLine loading={false} legend={false}>
        <div />
      </LeaderboardGridWithLoadingLine>,
    );
    expect(screen.queryByTestId("lb-legend")).toBeNull();
  });
});
