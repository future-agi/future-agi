// Compare Summary on a wide screen: long run names that share a prefix wrap
// in full instead of being cut to the same text, and Observed failures lists
// only the groups where a scored trial failed.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "src/utils/test-utils";
import {
  RUN_A,
  RUN_B,
  analysisRead,
  hooks,
  idleStats,
  metric,
  renderSummary,
  run,
  setPhone,
  state,
} from "./round3Fixtures";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

const LONG_A = "sdk-exec-prompt-variant-with-a-long-shared-prefix-alpha";
const LONG_B = "sdk-exec-prompt-variant-with-a-long-shared-prefix-beta";
const RUNS = [run(RUN_A, "#1", LONG_A), run(RUN_B, "#2", LONG_B)];
const available = { state: "available", reason: null };

const readWith = (groups) => {
  const read = analysisRead({
    runs: RUNS,
    metrics: [metric("h", "helpfulness", { [RUN_A]: 0.8, [RUN_B]: 0.7 })],
  });
  read.observed_failures = {
    groups,
    total: groups.length,
    has_more: false,
    availability: available,
  };
  return read;
};

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary run names on a wide screen", () => {
  it("wraps each full run name in the evaluation table instead of cutting it", () => {
    state({ data: readWith([]) });
    renderSummary();
    const table = screen.getByRole("table", { name: "Values for Helpfulness" });
    [`${LONG_A} (#1)`, `${LONG_B} (#2)`].forEach((name) => {
      const cellName = within(table).getByText(name);
      expect(cellName).toHaveAttribute("title", name);
      expect(cellName).toHaveStyle({
        whiteSpace: "normal",
        overflowWrap: "anywhere",
      });
      expect(cellName).not.toHaveStyle({ textOverflow: "ellipsis" });
      expect(cellName).not.toHaveStyle({ overflow: "hidden" });
    });
  });
});

describe("compare Summary observed failures with zero failed trials", () => {
  it("lists only the groups where a scored trial failed", () => {
    state({
      data: readWith([
        { run_id: RUN_A, metric: "h", failed_trials: 0, assessed_trials: 20 },
        { run_id: RUN_B, metric: "h", failed_trials: 3, assessed_trials: 20 },
      ]),
    });
    renderSummary();
    const list = screen.getByRole("list", { name: "Observed failures" });
    const items = within(list).getAllByRole("listitem");
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent(
      `${LONG_B} (#2): 3 of 20 scored trials failed Helpfulness.`,
    );
    expect(screen.queryByText(/0 of 20 scored trials failed/)).toBeNull();
  });

  it("says nothing about failed evaluations when no trial failed", () => {
    state({
      data: readWith([
        { run_id: RUN_A, metric: "h", failed_trials: 0, assessed_trials: 20 },
        { run_id: RUN_B, metric: "h", failed_trials: 0, assessed_trials: 20 },
      ]),
    });
    renderSummary();
    expect(screen.queryByText(/failed evaluations as recorded/)).toBeNull();
    expect(
      screen.queryByRole("list", { name: "Observed failures" }),
    ).toBeNull();
    expect(screen.queryByText(/scored trials failed/)).toBeNull();
    expect(
      screen.queryByRole("link", { name: /Show failing rows/ }),
    ).toBeNull();
  });

  it("does not claim failure groups it does not show when the list is capped", () => {
    const passing = Array.from({ length: 50 }, (_, i) => ({
      run_id: i % 2 ? RUN_B : RUN_A,
      metric: "h",
      failed_trials: 0,
      assessed_trials: 20,
    }));
    const read = readWith(passing);
    read.observed_failures.total = 52;
    read.observed_failures.has_more = true;
    state({ data: read });
    renderSummary();
    expect(screen.queryByText(/Showing the first 50 of 52/)).toBeNull();
    expect(
      screen.getByText("No failures in the first 50 of 52 evaluation groups."),
    ).toBeInTheDocument();
  });

  it("counts a capped list by the failed groups it shows", () => {
    const groups = [
      { run_id: RUN_A, metric: "h", failed_trials: 0, assessed_trials: 20 },
      { run_id: RUN_B, metric: "h", failed_trials: 3, assessed_trials: 20 },
    ];
    const read = readWith(groups);
    read.observed_failures.total = 52;
    read.observed_failures.has_more = true;
    state({ data: read });
    renderSummary();
    expect(
      screen.getByText(
        "Showing the failed groups among the first 50 of 52 evaluation groups.",
      ),
    ).toBeInTheDocument();
  });
});
