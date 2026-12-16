import { describe, expect, it } from "vitest";

import {
  SimulateApiHarnessEnvironmentsCompareRunsResponse,
  SimulateApiHarnessEnvironmentsRunPlanResponse,
  SimulateRunTestsExecutionsListResponse,
  SimulateV3TestExecutionAnalyticsResponse,
  SimulateV3TestExecutionCallsResponse,
} from "src/generated/api-contracts/api.zod";

// A run of the scenarios selected, not of a split: the server sends its split and
// locked version as null (simulate/services/harness_versioning/run_warnings.py::_versions
// and read.py::run_version_labels).
const LOCKED = {
  id: "0b5d0b1f-8d43-4c55-9d3e-7d4c1a526a10",
  label: "2026.11.1",
  locked: true,
};

const plan = (versions: Record<string, unknown>) => ({
  versions: { agent: null, environment: null, suite: null, ...versions },
  warnings: [],
  bundle_cached: null,
  blocked_tools: [],
  runnable: true,
  blocked_code: null,
  held_back: 0,
  // The run's calls (scenarios × trials) against the per-run ceiling.
  trials: 2,
  calls: 2,
  max_executions: 200,
  cost: {
    available: false,
    reason: "billing_off",
    low: null,
    high: null,
    per_call_low: null,
    per_call_high: null,
    basis_runs: 0,
    assumptions: [],
    max_allowed: null,
  },
});

describe("generated run-plan response", () => {
  it("accepts a run without a split", () => {
    const body = plan({ split: null, locked_version: null });

    expect(SimulateApiHarnessEnvironmentsRunPlanResponse.parse(body)).toEqual(
      body,
    );
  });

  it("accepts a split run and the scenarios it would run", () => {
    const body = {
      ...plan({ split: "test", locked_version: LOCKED }),
      scenario_keys: ["cancel-active-ride"],
    };

    expect(SimulateApiHarnessEnvironmentsRunPlanResponse.parse(body)).toEqual(
      body,
    );
  });
});

describe.each([
  [
    "analytics scenario risk",
    SimulateV3TestExecutionAnalyticsResponse.shape.scenario_risk.element.shape,
  ],
  [
    "analytics reliability row",
    SimulateV3TestExecutionAnalyticsResponse.shape.reliability.shape.rows
      .element.shape,
  ],
  [
    "analytics evaluation",
    SimulateV3TestExecutionAnalyticsResponse.shape.evaluations.element.shape,
  ],
  [
    "analytics provider",
    SimulateV3TestExecutionAnalyticsResponse.shape.provider_breakdown.element
      .shape,
  ],
  [
    "analytics modality",
    SimulateV3TestExecutionAnalyticsResponse.shape.modality_breakdown.element
      .shape,
  ],
  [
    "analytics trend",
    SimulateV3TestExecutionAnalyticsResponse.shape.trends.element.shape,
  ],
  ["calls summary", SimulateV3TestExecutionCallsResponse.shape.summary.shape],
])("generated analytics rate fields", (_name, shape) => {
  it("accepts null and zero but rejects strings", () => {
    expect(shape.pass_rate.safeParse(null).success).toBe(true);
    expect(shape.pass_rate.safeParse(0).success).toBe(true);
    expect(shape.pass_rate.safeParse("0").success).toBe(false);
  });
});

// Both roles now use runs[].execution rather than versions.current/against.
const comparedExecution =
  SimulateApiHarnessEnvironmentsCompareRunsResponse.shape.runs.element.shape
    .execution.shape;

describe.each([
  ["compare, current run", comparedExecution],
  ["compare, against run", comparedExecution],
  [
    "executions list",
    SimulateRunTestsExecutionsListResponse.shape.results.unwrap().element.shape,
  ],
  [
    "execution calls",
    SimulateV3TestExecutionCallsResponse.shape.execution.shape,
  ],
])("generated %s fields", (_name, shape) => {
  it("accept a null split and locked version", () => {
    expect(shape.split.safeParse(null).success).toBe(true);
    expect(shape.locked_version.safeParse(null).success).toBe(true);
  });

  it("accept a split and its locked version", () => {
    expect(shape.split.parse("train")).toBe("train");
    expect(shape.locked_version.parse(LOCKED)).toEqual(LOCKED);
  });
});
