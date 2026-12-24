import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { runsFixture } from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/runs";
import { compareBody } from "src/sections/simulate/environments/workspace/rl/__tests__/fixtures/support";
import { compareFromApi, runsFromApi } from "src/api/rl-training/trainingRuns";

const reads = vi.hoisted(() => ({ compare: null }));
vi.mock("src/api/rl-training/trainingRuns", async (importOriginal) => ({
  ...(await importOriginal()),
  useCompare: () => reads.compare,
  useTrainingRuns: () => ({
    data: runsFromApi({
      ...runsFixture.full,
      count: 12,
      results: runsFixture.full.results.slice(0, 10),
    }),
  }),
}));

const { default: RlCompareView } = await import("../RlCompareView");

// rebook-ppo-<k> is results[k]; run 2 is the hosted "run 2a4c".
const runK = (k) => runsFixture.full.results[k];
const comparingIn = (mode, ...ks) => ({
  data: compareFromApi(compareBody(ks.map(runK), mode)),
  isError: false,
  refetch: vi.fn(),
});
const comparing = (...ks) => comparingIn("full", ...ks);
const theme = createTheme({ palette: palette("light") });
const onChangeRuns = vi.fn();
const view = (runIds) => (
  <ThemeProvider theme={theme}>
    <RlCompareView
      env={{ id: "env-1" }}
      runIds={runIds}
      onBack={vi.fn()}
      onChangeRuns={onChangeRuns}
    />
  </ThemeProvider>
);
const idsOf = (...ks) => ks.map((k) => runK(k).run_ref);
const renderView = (runIds = ["a", "b"]) => render(view(runIds));
const scoreRow = (label) => {
  const cells = [];
  let cell = screen.getByText(label);
  for (let i = 0; i < 3; i += 1) {
    cells.push(cell.textContent);
    cell = cell.nextElementSibling;
  }
  return cells.join(" | ");
};

beforeEach(() => onChangeRuns.mockReset());

describe("RlCompareView", () => {
  it("puts compare/'s headline change on the held-out row when both ends have a score", () => {
    // ppo-4 (baseline, held-out 75%) to run 2 (90%).
    reads.compare = comparing(4, 2);
    renderView();
    expect(
      screen.getByText("Better on held-out scenarios"),
    ).toBeInTheDocument();
    expect(scoreRow("Held-out score")).toBe(
      "Held-out score | 75% → 90% | +15 pts",
    );
    expect(screen.getByText("+15 pts")).toHaveStyle({
      color: theme.palette.status.success.fg,
    });
    // The training row has its own call: 4 pts is not enough.
    expect(scoreRow("Training score")).toBe(
      "Training score | 51% → 55% | too small to tell",
    );
  });

  it("calls the training change on its own when there is no held-out score on one side", () => {
    // ppo-12 (41%, no held-out test) to ppo-1 (57%, none either).
    reads.compare = comparing(12, 1);
    renderView();
    expect(
      screen.getByText("Better on training scenarios"),
    ).toBeInTheDocument();
    expect(scoreRow("Held-out score")).toBe(
      "Held-out score | Not scored → Not scored | ",
    );
    expect(scoreRow("Training score")).toBe(
      "Training score | 41% → 57% | +16 pts",
    );
    expect(screen.getByText("+16 pts")).toHaveStyle({
      color: theme.palette.status.success.fg,
    });
  });

  it.each([
    [0.096, 3, "Training score change is under 10 points, too small to tell"],
    [0.096, 2, "Not enough training scores to tell"],
    [0.3, 2, "Not enough training scores to tell"],
  ])(
    "says why a %s change on %s scores gets no call",
    (delta, fewestScored, line) => {
      const { data, ...read } = comparing(12, 1);
      const training = { delta, verdict: "not enough to tell", fewestScored };
      reads.compare = {
        ...read,
        data: { ...data, headline: { ...data.headline, training } },
      };
      renderView();
      expect(screen.getByText(line)).toBeInTheDocument();
    },
  );

  it("doesn't blame size for a held-out change whose score count isn't sent", () => {
    const { data, ...read } = comparing(4, 2);
    const headline = {
      ...data.headline,
      delta: 0.04,
      verdict: "not enough to tell",
    };
    reads.compare = { ...read, data: { ...data, headline } };
    renderView();
    expect(
      screen.getByText("Not enough held-out scores to tell"),
    ).toBeInTheDocument();
  });

  it("colours a worse held-out change red", () => {
    // ppo-4 (75%) to run 2, its held-out 15 pts lower.
    reads.compare = comparingIn("worse", 4, 2);
    renderView();
    expect(screen.getByText(/15 pts$/)).toHaveStyle({
      color: theme.palette.status.danger.fg,
    });
  });

  it("shows three runs, each removable, and adds only the same kind", async () => {
    reads.compare = comparing(7, 4, 2);
    renderView(idsOf(7, 4, 2));
    const chips = screen.getAllByTestId("rl-compare-chip");
    expect(chips.map((chip) => chip.textContent)).toEqual([
      expect.stringMatching(/^rebook-ppo-7 · \d+%baseline$/),
      expect.stringMatching(/^rebook-ppo-4/),
      expect.stringMatching(/^run 2a4c/),
    ]);
    expect(screen.getAllByTestId("rl-compare-row")[0].children).toHaveLength(4);
    await userEvent.click(
      screen.getByRole("button", { name: "Remove rebook-ppo-4" }),
    );
    expect(onChangeRuns).toHaveBeenLastCalledWith(idsOf(7, 2));
    await userEvent.click(screen.getByRole("button", { name: "Add run" }));
    const menu = within(screen.getByRole("menu"));
    // ppo-3 and ppo-9 train a model, so only the other agents are offered.
    expect(menu.queryByText("rebook-ppo-3")).toBeNull();
    await userEvent.click(menu.getByText("rebook-ppo-5"));
    // Oldest first, so the baseline and the latest run stay the ends.
    expect(onChangeRuns).toHaveBeenLastCalledWith(idsOf(7, 5, 4, 2));
  });

  it("keeps both of two adds made while the first one loads", async () => {
    reads.compare = comparing(7, 4);
    const { rerender } = renderView(idsOf(7, 4));
    await userEvent.click(screen.getByRole("button", { name: "Add run" }));
    await userEvent.click(
      within(screen.getByRole("menu")).getByText("rebook-ppo-5"),
    );
    expect(onChangeRuns).toHaveBeenLastCalledWith(idsOf(7, 5, 4));
    // The URL has three runs; the answer on screen still has two.
    rerender(view(idsOf(7, 5, 4)));
    await userEvent.click(screen.getByRole("button", { name: "Add run" }));
    const menu = within(screen.getByRole("menu"));
    expect(menu.queryByText("rebook-ppo-5")).toBeNull();
    await userEvent.click(menu.getByText("run 2a4c"));
    expect(onChangeRuns).toHaveBeenLastCalledWith(idsOf(7, 5, 4, 2));
  });

  it("loads as the same blocks with their labels, and fails with the reason and one Try again", async () => {
    reads.compare = { data: undefined, isError: false, refetch: vi.fn() };
    const { unmount } = renderView();
    expect(screen.getByText("Training score")).toBeInTheDocument();
    expect(screen.getByTestId("rl-compare-table-skeleton")).toHaveTextContent(
      "Scenario",
    );
    expect(screen.queryByRole("progressbar")).toBeNull();
    unmount();
    // A mixed pick (a link made by hand) answers 400 compare_mixed; its message shows.
    reads.compare = {
      data: undefined,
      isError: true,
      error: {
        error: "compare_mixed",
        message: "Cannot compare model runs with agent runs.",
        statusCode: 400,
      },
      refetch: vi.fn(),
    };
    renderView();
    expect(
      screen.getByText("Cannot compare model runs with agent runs."),
    ).toBeInTheDocument();
    const retry = screen.getAllByRole("button", { name: "Try again" });
    expect(retry).toHaveLength(1);
    await userEvent.click(retry[0]);
    expect(reads.compare.refetch).toHaveBeenCalled();
  });

  it("says the limit, with no Try again, for a link with too many runs", () => {
    reads.compare = { data: undefined, isError: false, refetch: vi.fn() };
    renderView(["a", "b", "c", "d", "e", "f"]);
    expect(screen.getByText("You can compare 2 to 5 runs")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.queryByTestId("rl-compare-table-skeleton")).toBeNull();
  });
});
