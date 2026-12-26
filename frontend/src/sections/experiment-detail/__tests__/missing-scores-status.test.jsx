/* eslint-disable react/prop-types */
// A run whose evaluator was refused (a usage limit) ends `completed` while its
// scores are missing. The runs list, the header of every tab and the run's
// status say how many, why and how to get them, and are never plain green.
import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ runs: [] }));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({
    data: { id: "e1", name: "Two bots", dataset_id: "ds", runs: h.runs },
  }),
  useDatasetRuns: () => ({ data: { results: [], pinned_run_id: null } }),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({ data: [{ datasetId: "ds", name: "Bots" }] }),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: () => ({ data: { rows: [] } }),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: true } }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../iterate/IterateButton", () => ({
  default: () => null,
  iterateDoorHref: () => "/x?iterate=1",
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("../DevelopExperimentSelect", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
// The tooltip's words, without hovering.
vi.mock("src/components/tooltip", () => ({
  default: ({ show, title, children }) => (
    <div>
      {children}
      {show && <div data-testid="tip">{title}</div>}
    </div>
  ),
}));

import { UpdatedCell } from "src/sections/develop-detail/ExperimentTab/R4Cells";
import RunStatusCell from "src/sections/develop-detail/ExperimentTab/RunStatusCell";
import RunStatusChip from "src/sections/common/Runs/RunStatusChip";
import ExperimentRow from "../ExperimentRow";
import {
  evalFailuresTip,
  missingScoresOf,
  withEvalFailures,
} from "../results/evalFailureShare";

const STORED =
  "Rate limit reached. Please try again later or upgrade your plan.";
const TIP =
  "51 scores are missing. The evaluation failed: Rate limit reached. Try again later. Get them on the experiment's Data tab: open the menu of the evaluator's column and choose Re-score this eval.";

// What GET /model-hub/datasets/<id>/runs/ and the experiment's own `runs` send
// (results_catalog.project_run and results_grid.progress_by_run; the last two
// keys are there only when scores failed, see test_run_missing_scores.py).
const run = (id, failed, reason = STORED) => ({
  run_id: id,
  dataset_id: "ds",
  experiment_id: "e1",
  experiment_name: "Two bots",
  label: `#${id}`,
  name: "Plain bot",
  status: "completed",
  task_kind: "external",
  comparison_group: "g",
  counts: { pending: 0, running: 0, completed: 40, failed: 0, skipped: 0 },
  progress: {
    status: "Completed",
    unit: "examples",
    total: 40,
    done: 40,
    scored: failed ? 0 : 40,
    errors: 0,
    recorded: 40,
    recorded_unit: "trials",
    trial_total: 40,
    availability: null,
    ...(failed ? { scores_failed: failed, scores_failed_reason: reason } : {}),
  },
  first_error: null,
  metrics: {},
});

const show = (page) => {
  window.history.pushState({}, "", "/dashboard/develop/experiment/e1/summary");
  return render(
    <Routes>
      <Route
        path="/dashboard/develop/experiment/:experimentId/:tab"
        element={page}
      />
    </Routes>,
  );
};
const colorOf = (text) =>
  getComputedStyle(screen.getByText(text).closest(".MuiChip-root")).color;
const tips = () => screen.queryAllByTestId("tip").map((t) => t.textContent);

afterEach(cleanup);

describe("a finished run with missing scores", () => {
  it("is counted from the runs' own answer, over every run", () => {
    expect(missingScoresOf([run("1", 40), run("2", 11), run("3", 0)])).toEqual({
      count: 51,
      reason: "The evaluation failed: Rate limit reached. Try again later.",
    });
    expect(missingScoresOf([run("3", 0)]).count).toBe(0);
    // Still going: its scores may come.
    const going = { ...run("1", 40), status: "running" };
    expect(missingScoresOf([going]).count).toBe(0);
    expect(missingScoresOf(null).count).toBe(0);
  });

  it("says how many, why and how to get them, without naming a plan", () => {
    const missing = missingScoresOf([run("1", 51)]);
    expect(withEvalFailures("Completed", missing)).toBe(
      "Completed · 51 scores missing",
    );
    expect(evalFailuresTip(missing)).toBe(TIP);
    expect(TIP).not.toMatch(/plan/i);
    // Any other failure: the server sends the count without a reason.
    expect(evalFailuresTip(missingScoresOf([run("1", 1, null)]))).toBe(
      "1 score is missing. Get it on the experiment's Data tab: open the menu of the evaluator's column and choose Re-score this eval.",
    );
  });

  it("shows it in the header of a tab that loads no results", () => {
    h.runs = [run("1", 40), run("2", 11)];
    show(<ExperimentRow />);
    expect(screen.getByText("Completed · 51 scores missing")).toBeVisible();
    expect(tips()).toContain(TIP);
  });

  it("leaves the header of a fully scored experiment as it is", () => {
    h.runs = [run("1", 0)];
    show(<ExperimentRow />);
    expect(screen.getByText("Completed")).toBeVisible();
    expect(tips().join(" ")).not.toMatch(/missing/);
  });

  it.each([
    // A Re-score or a rerun keeps the earlier run beside the new one.
    ["was run or scored again since", { native_config_id: "bot", ordinal: 2 }],
    ["the page no longer shows", { comparison_group: "h" }],
  ])("does not count an earlier run that %s", (_, newer) => {
    const earlier = { ...run("1", 40), native_config_id: "bot", ordinal: 1 };
    h.runs = [{ ...run("2", 0), ...newer }, earlier];
    show(<ExperimentRow />);
    expect(screen.getByText("Completed")).toBeVisible();
    expect(tips().join(" ")).not.toMatch(/missing/);
  });

  it("shows it in the status column of the runs list", () => {
    const row = run("1", 51);
    show(<RunStatusCell node={{}} data={row} context={{ allRuns: [row] }} />);
    expect(screen.getByTestId("run-missing-scores")).toHaveTextContent(
      "51 scores missing",
    );
    expect(tips().join(" ")).toContain(TIP);
  });

  // The runs list hides its Status column until it is switched on.
  it("shows it in the Updated column in place of the time", () => {
    const updated = (failed) => {
      const row = {
        ...run("1", failed),
        completed_at: "2026-12-24T10:00:00Z",
      };
      show(<UpdatedCell node={{}} data={row} context={{ allRuns: [row] }} />);
    };
    updated(51);
    expect(screen.getByTestId("run-missing-scores")).toHaveTextContent(
      "51 scores missing",
    );
    expect(tips().join(" ")).toContain(TIP);
    cleanup();
    updated(0);
    expect(screen.queryByTestId("run-missing-scores")).toBeNull();
    expect(screen.queryByText("Completed")).toBeNull();
  });

  it("is not green", () => {
    show(<RunStatusChip run={run("1", 0)} />);
    const green = colorOf("Completed");
    cleanup();
    show(<RunStatusChip run={run("1", 51)} />);
    expect(colorOf("Completed")).not.toBe(green);
  });
});
