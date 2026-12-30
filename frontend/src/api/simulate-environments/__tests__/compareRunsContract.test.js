import { describe, expect, it } from "vitest";

import { SimulateApiHarnessEnvironmentsCompareRunsResponse } from "src/generated/api-contracts/api.zod";
import { RUN, compareScenarioRunsResponse } from "../_fixtures/compareRuns";

// A call's fields the generated schema reads as never null, which the calls
// page's own serializer sends as null.
const NULLABLE_CALL_FIELDS = new Set([
  "csat_reason",
  "failure_domain",
  "failure_code",
  "trial_index",
]);
const NULLABLE_EVAL_FIELDS = new Set(["passed", "pass_threshold"]);
// The generated schema reads "any JSON" as an object, so an evaluation's plain
// value, and its null `passed`, are the server's own shape there.
const isNullTypeIssue = (issue) =>
  issue.received === "null" || /received null$/.test(issue.message ?? "");

const generatorGap = (issue) => {
  if (issue.code !== "invalid_type" || issue.path[0] !== "rows") return false;
  const field = issue.path.at(-1);
  // A scenario's cause, null when every trial passed (x-nullable in the schema).
  if (issue.path[2] === "results" && issue.path.length === 5) {
    return field === "cause" && isNullTypeIssue(issue);
  }
  if (issue.path.includes("evaluations")) {
    return (
      field === "value" ||
      (NULLABLE_EVAL_FIELDS.has(field) && isNullTypeIssue(issue))
    );
  }
  return (
    issue.path[2] === "trials" &&
    issue.path[4] === "calls" &&
    issue.path.length === 8 &&
    isNullTypeIssue(issue) &&
    NULLABLE_CALL_FIELDS.has(field)
  );
};

const issuesOf = (response) =>
  (
    SimulateApiHarnessEnvironmentsCompareRunsResponse.safeParse(response).error
      ?.issues ?? []
  ).filter((issue) => !generatorGap(issue));

describe("compare runs fixture", () => {
  it("matches the generated response contract", () => {
    expect(issuesOf(compareScenarioRunsResponse())).toEqual([]);
  });

  it("allows a row with none of its scenario-level columns", () => {
    const response = compareScenarioRunsResponse();
    Object.assign(response.rows[0], {
      persona: null,
      persona_details: null,
      situation: null,
      ideal_outcome: null,
    });

    expect(issuesOf(response)).toEqual([]);
  });

  it("allows a call the harness never tagged with a trial", () => {
    const response = compareScenarioRunsResponse();
    response.rows[0].trials[0].calls[
      response.baseline_execution_id
    ][0].trial_index = null;

    expect(issuesOf(response)).toEqual([]);
  });

  it("would catch a field the mappers read going missing or null", () => {
    const response = compareScenarioRunsResponse();
    response.rows[0].row_id = null;
    delete response.runs[0].summary.pass_rate;
    delete response.runs[0].execution.summary.pass_rate;
    response.runs[0].execution.summary.measured = null;
    delete response.rows[0].trials;
    delete response.rows[1].results[RUN.b].trials_passed;
    delete response.runs[0].scenario_result_counts;
    response.scenario_status_counts.flaky = null;

    const caught = issuesOf(response).map((issue) => issue.path.join("."));

    expect(caught).toEqual(
      expect.arrayContaining([
        "rows.0.row_id",
        "runs.0.summary.pass_rate",
        "runs.0.execution.summary.pass_rate",
        "runs.0.execution.summary.measured",
        "rows.0.trials",
        `rows.1.results.${RUN.b}.trials_passed`,
        "runs.0.scenario_result_counts",
        "scenario_status_counts.flaky",
      ]),
    );
  });
});
