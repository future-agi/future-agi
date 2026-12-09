// Compare runs from the run list: the selection bar, the toolbar button and
// the selection banner follow the compare page's one rule (planCompare).
// Picking 3 runs where 1 sits in another comparison group reads "Compare 2
// of 3 runs" with the reason; picking runs where no two line up turns
// Compare off and says why; the banner names the baseline and candidate the
// compare link opens with.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import SelectionBar from "../SelectionBar";
import { CompareRunsButton } from "../LeaderboardToolbarMenus";
import LeaderboardAnswer, { defaultPair } from "../LeaderboardAnswer";
import { selectionCompare } from "../selectionCompare";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Selection/RunSelectionMore", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "default" }),
}));

let getSpy = null;
afterEach(() => {
  cleanup();
  getSpy?.mockRestore();
  getSpy = null;
});

const run = (n, group, rate, version = 2) => ({
  run_id: `${String(n).repeat(8)}-0000-4000-8000-00000000000${n}`,
  label: `#${n}`,
  experiment_id: "exp-1",
  experiment_name: "Experiment 1",
  status: "Completed",
  listed: true,
  target_type: "prompt",
  created_at: `2026-01-0${n}T00:00:00Z`,
  comparison_group: group,
  dataset_version: { id: `v${version}`, number: version },
  trials: 1,
  progress: { done: 20, total: 20, errors: 0 },
  success_rate: { passed: Math.round(rate * 20), total: 20 },
});

// #1 is the oldest run and the only one on the old plan (dataset v1).
const R1 = run(1, "plan-old", 0.5, 1);
const R2 = run(2, "plan-new", 0.9);
const R3 = run(3, "plan-new", 0.95);
const RUNS = [R1, R2, R3];

const renderBar = (selected, navigate = vi.fn()) => {
  render(
    <SelectionBar
      selected={selected}
      allRuns={RUNS}
      datasetId="dataset-1"
      baselineId={null}
      pinnedRunId={null}
      canEdit
      canDelete
      navigate={navigate}
      onPin={() => {}}
      onRerun={() => {}}
      onDelete={() => {}}
      onCancel={() => {}}
    />,
  );
  return navigate;
};

const compareButton = () =>
  within(screen.getByRole("group", { name: "Actions on the selected runs" }))
    .getAllByRole("button")
    .find((b) => /^Compare/.test(b.textContent));

describe("selection bar: Compare follows the compare page's rule", () => {
  it("reads 'Compare 2 of 3 runs' with the reason when one run is left out", () => {
    const navigate = renderBar([R1, R2, R3]);
    const button = compareButton();
    expect(button.textContent).toMatch(/^Compare 2 of 3 runs/);
    expect(button).not.toBeDisabled();
    const reason = screen.getByTestId("selection-compare-reason");
    expect(reason.textContent).toMatch(/#1 is left out/);
    expect(reason.textContent).toMatch(/line up/);
    fireEvent.click(button);
    const search = new URLSearchParams(navigate.mock.calls[0][0].split("?")[1]);
    expect(search.get("runs")).toBe(`${R2.run_id},${R1.run_id},${R3.run_id}`);
    expect(search.get("baseline")).toBe(R2.run_id);
    expect(search.get("cand")).toBe(R3.run_id);
  });

  it("turns Compare off and says why when no two picked runs line up", () => {
    renderBar([R1, run(4, "plan-x", 0.6)]);
    const button = compareButton();
    expect(button.textContent).toMatch(/^Compare 2 runs/);
    expect(button).toBeDisabled();
    expect(screen.getByTestId("selection-compare-reason").textContent).toMatch(
      /line up/,
    );
  });

  it("shows no reason line when every picked run lines up", () => {
    renderBar([R2, R3]);
    expect(compareButton().textContent).toMatch(/^Compare 2 runs/);
    expect(screen.queryByTestId("selection-compare-reason")).toBeNull();
  });
});

describe("toolbar Compare button", () => {
  it("names the runs it keeps out of the runs picked", () => {
    render(<CompareRunsButton count={3} kept={2} tip="Compare #2, #3" />);
    const button = screen.getByTestId("lb-toolbar-compare");
    expect(button.textContent).toMatch(/Compare 2 of 3/);
    expect(button).toHaveAccessibleName("Compare 2 of 3 selected runs");
  });
});

describe("selection banner: the same pair as the compare link", () => {
  const numbers = {
    byRun: Object.fromEntries(
      RUNS.map((r) => [
        r.run_id,
        { rate: { rate: r.success_rate.passed / 20, n: 20 } },
      ]),
    ),
  };

  it("names the baseline and candidate the compare link opens with", () => {
    const picked = new Set(RUNS.map((r) => r.run_id));
    const pair = defaultPair(numbers, RUNS, null, picked, { allRuns: RUNS });
    const link = selectionCompare(RUNS, { allRuns: RUNS });
    expect(pair).toMatchObject({ kind: "selection", baseId: R2.run_id });
    expect(pair.baseId).toBe(link.baselineId);
    expect(pair.candId).toBe(link.candId);
    expect(pair.candId).toBe(R3.run_id);
  });

  it("never pairs ticked runs that don't line up on the rows both ran", () => {
    const R4 = run(4, "plan-x", 0.6);
    const picked = new Set([R1.run_id, R4.run_id]);
    const pair = defaultPair(numbers, [R1, R4], null, picked, {
      allRuns: [R1, R4],
    });
    expect(pair?.kind).not.toBe("selection");
  });

  it("says the two runs don't line up instead of answering on the rows both ran", () => {
    getSpy = vi
      .spyOn(axios, "get")
      .mockImplementation(() => new Promise(() => {}));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const pairNumbers = {
      byRun: {
        [R1.run_id]: { rate: { rate: 0.5, n: 20 } },
        [R2.run_id]: { rate: { rate: 0.9, n: 20 } },
      },
      matrix: { rows: [], columns: {} },
    };
    render(
      <QueryClientProvider client={client}>
        <LeaderboardAnswer
          runs={[R1, R2]}
          allRuns={[R1, R2]}
          numbers={pairNumbers}
          baselineRun={R1}
          datasetId="dataset-1"
          datasetKind="default"
          selectedIds={new Set([R1.run_id, R2.run_id])}
        />
      </QueryClientProvider>,
    );
    const line = screen.getByTestId("leaderboard-apart");
    expect(line.textContent).toMatch(/line up/);
    expect(line.textContent).toMatch(/dataset v2/);
    expect(screen.queryByTestId("leaderboard-lineup-note")).toBeNull();
    expect(screen.queryByText(/both ran/)).toBeNull();
  });
});
