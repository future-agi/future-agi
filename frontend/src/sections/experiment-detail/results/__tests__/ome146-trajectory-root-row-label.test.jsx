import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "src/utils/test-utils";
import TrajectoryTab from "../drawer/TrajectoryTab";

const seen = vi.hoisted(() => ({ rootLabels: [] }));

// Only the trace view is stubbed so the test reads the root labels the tab
// hands it; the tab's own row naming stays real.
vi.mock("src/sections/common/Trajectory/RunTrajectory", () => ({
  default: (props) => {
    seen.rootLabels.push(props.rootLabels);
    return null;
  },
}));
vi.mock("../drawer/EvalStepsList", () => ({ default: () => null }));
vi.mock("src/sections/common/Runs/RunProvenance", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/r2", async () => ({
  ...(await vi.importActual("src/api/develop/r2")),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
const kind = vi.hoisted(() => ({ value: "rows" }));
vi.mock("src/sections/common/Datasets/datasetKind", async () => ({
  ...(await vi.importActual("src/sections/common/Datasets/datasetKind")),
  useDatasetKind: () => ({ kind: kind.value, isLoading: false }),
}));
vi.mock("src/sections/common/Trajectory/useRunMarkers", () => ({
  default: () => ({
    byRun: {},
    traceOf: () => null,
    marksOf: () => null,
    isLoading: false,
  }),
}));

const RUN = { run_id: "run-a", label: "A", target_type: "prompt" };
const OTHER = { run_id: "run-b", label: "B", target_type: "prompt" };
const result = { status: "completed", trials: 1, trace_ids: ["trace-a"] };
const row = {
  example_id: "row-first",
  row_order: 0,
  results: { [RUN.run_id]: result, [OTHER.run_id]: result },
};

const mount = (route = "/") => {
  window.history.replaceState({}, "", route);
  render(
    <TrajectoryTab
      datasetId="dataset-1"
      row={row}
      runs={[RUN, OTHER]}
      focusedRunId={RUN.run_id}
    />,
  );
};

afterEach(() => {
  cleanup();
  seen.rootLabels = [];
  kind.value = "rows";
});

describe("OME-146 trajectory root names the row 1-based", () => {
  it("labels the first row as Row 1 on the trace root", () => {
    mount("/?vs=none");
    expect(seen.rootLabels.at(-1).a).toBe("Row 1 · try 1 of 1");
  });

  it("labels both roots as Row 1 when comparing with another run", () => {
    mount(`/?vs=${OTHER.run_id}`);
    const labels = seen.rootLabels.at(-1);
    expect(labels.a).toBe("Row 1 · try 1 of 1");
    expect(labels.b).toBe("Row 1 · try 1 of 1");
  });

  it("labels the first task as T1 in a task suite", () => {
    kind.value = "task_suite";
    mount("/?vs=none");
    expect(seen.rootLabels.at(-1).a).toBe("T1 · try 1 of 1");
  });
});
