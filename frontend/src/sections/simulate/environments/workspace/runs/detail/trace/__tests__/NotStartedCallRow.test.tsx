import { describe, expect, it } from "vitest";
import { Table, TableBody, TableRow } from "@mui/material";
import { render, screen } from "src/utils/test-utils";
import { TraceCell } from "../traceRowCells";
import { callRowOutcome, isCallNotStarted } from "../traceTable.constants";
import {
  mapCallRow,
  toScenarioRows,
} from "src/api/simulate-environments/runCalls";

describe("usage_exhausted call row rendering", () => {
  it("renders usage_exhausted calls as Not started (not charged) with no raw failure code", () => {
    const task = {
      id: "call-1",
      scenario: "Refund within 30 days",
      status: "unmeasured",
      failureDomain: "platform_sync",
      failureCode: "usage_exhausted",
      outcomeReason: "usage_exhausted",
      durationMs: 0,
      scoringStatus: "not_applicable",
      subGoalResults: [],
      evalResults: [],
    };

    expect(isCallNotStarted(task)).toBe(true);
    expect(callRowOutcome(task)).toMatchObject({
      status: "not_started",
      label: "Not started",
      role: "neutral",
    });

    render(
      <Table>
        <TableBody>
          <TableRow>
            <TraceCell columnKey="callDetails" task={task} />
          </TableRow>
        </TableBody>
      </Table>,
    );

    expect(screen.getByText("Not started")).toBeVisible();
    expect(screen.getByText("Not charged")).toBeVisible();
    expect(screen.queryByText(/usage_exhausted/)).toBeNull();
    expect(screen.queryByText("0.0s")).toBeNull();
  });

  it("renders a scenario row whose first trial was refused as Not started", () => {
    // A stopped run's page as the server sends it with rows=scenarios.
    const page = toScenarioRows({
      rows: "scenarios",
      results: [
        {
          id: "call-1",
          scenario: "Refund within 30 days",
          outcome: "cancelled",
          execution_status: "cancelled",
          outcome_reason: "Stopped before it finished: the run was cancelled",
          failure_domain: "platform_sync",
          failure_code: "usage_exhausted",
          scoring_status: "not_applicable",
          sub_goal_results: [],
          evaluations: [],
        },
      ],
      scenarios: [
        {
          scenario_key: "refund-001",
          scenario: "refund-001",
          result: "not_scored",
          trials_passed: 0,
          trials_total: 1,
          trials: [
            {
              trial_index: 1,
              outcome: "cancelled",
              call_execution_id: "call-1",
            },
          ],
          evaluations: [],
          cause: "Stopped before it finished: the run was cancelled",
        },
      ],
      groups: [],
    });
    const task = mapCallRow(page.results[0]);
    expect(task.scenarioResult).toBe("not_scored");

    render(
      <Table>
        <TableBody>
          <TableRow>
            <TraceCell columnKey="callDetails" task={task} />
          </TableRow>
        </TableBody>
      </Table>,
    );

    expect(screen.getByText("Not started")).toBeVisible();
    expect(screen.getByText("Not charged")).toBeVisible();
    expect(screen.queryByText(/the run was cancelled/)).toBeNull();
    expect(screen.queryByText(/usage_exhausted/)).toBeNull();
  });
});
