import { describe, expect, it } from "vitest";
import {
  dueFromDateInput,
  isOverdue,
  moveLines,
  openAssignmentOf,
  openAssignmentOnAnyRun,
  pillOf,
} from "../assignModel";

const ME = "30000000-0000-4000-8000-000000000001";
const OTHER = "30000000-0000-4000-8000-000000000002";
const assignment = {
  id: "40000000-0000-4000-8000-000000000001",
  dataset_id: "10000000-0000-4000-8000-000000000001",
  row_id: "20000000-0000-4000-8000-000000000001",
  example_id: null,
  run_id: null,
  status: "open",
  assignee: { id: ME, name: "Reviewer" },
  assigned_by: { id: ME, name: "Reviewer" },
  due_at: null,
  note: "",
};

// Production grid/HTTP integration lives in DevelopDataV2.assignments.test.jsx;
// there is intentionally no active table-query observer standing in for a grid.
describe("assignment contract", () => {
  it("keeps Results identities distinct from dataset pills and reassignment warnings", () => {
    const a = {
      ...assignment,
      example_id: "50000000-0000-4000-8000-000000000001",
      run_id: "60000000-0000-4000-8000-000000000001",
    };
    expect(openAssignmentOf([a], a.example_id, a.run_id)).toEqual(a);
    expect(openAssignmentOf([a], a.row_id)).toBeNull();
    expect(openAssignmentOnAnyRun([a], a.row_id)).toEqual(a);
    expect(
      moveLines([a.example_id], [a], "Teammate", OTHER, ME, a.run_id),
    ).toEqual(["This row is assigned to you; it moves to Teammate."]);
    expect(moveLines([a.row_id], [a], "Teammate", OTHER, ME)).toEqual([]);
  });

  it("waits until the end of the local due day, including daylight-saving days", () => {
    const now = new Date(2026, 9, 22, 16).getTime();
    const a = {
      ...assignment,
      due_at: new Date(2026, 9, 22, 1).toISOString(),
    };
    expect(isOverdue(a, now)).toBe(false);
    expect(pillOf(a, ME, now).tone).toBe("amber");
    expect(isOverdue(a, new Date(2026, 9, 23).getTime())).toBe(true);
    const tomorrow = { ...a, due_at: new Date(2026, 9, 23, 1).toISOString() };
    expect(isOverdue(tomorrow, now)).toBe(false);
    const fallBack = { ...a, due_at: new Date(2026, 10, 1).toISOString() };
    expect(isOverdue(fallBack, new Date(2026, 10, 1, 23, 30).getTime())).toBe(
      false,
    );
    expect(dueFromDateInput("2026-11-01")).toBe(
      new Date(2026, 10, 1, 23, 59, 59, 999).toISOString(),
    );
  });
});
