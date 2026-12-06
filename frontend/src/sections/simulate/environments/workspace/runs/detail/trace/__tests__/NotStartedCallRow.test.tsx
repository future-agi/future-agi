import { describe, expect, it } from "vitest";
import { Table, TableBody, TableRow } from "@mui/material";
import { render, screen } from "src/utils/test-utils";
import { TraceCell } from "../traceRowCells";
import { callRowOutcome, isCallNotStarted } from "../traceTable.constants";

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
});
