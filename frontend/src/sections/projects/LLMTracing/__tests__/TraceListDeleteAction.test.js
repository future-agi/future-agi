import { describe, expect, it } from "vitest";
import {
  TRACE_DELETE_NOTICE,
  traceListDeleteActions,
} from "src/components/traceDetail/traceDelete";

// The trace list's Actions menu entry: offered only inside a project, counted
// from the picked ids it would send, and refused for a select-all.
describe("trace list delete action", () => {
  it("counts the picked trace ids", () => {
    const [action] = traceListDeleteActions({
      projectId: "project-1",
      pickedIds: ["t-1", "t-2"],
      canDelete: true,
    });

    expect(action).toMatchObject({
      id: "delete",
      label: "Delete 2 traces",
      disabled: false,
    });
  });

  it("is not offered outside a project", () => {
    expect(
      traceListDeleteActions({
        projectId: null,
        pickedIds: ["t-1"],
        canDelete: true,
      }),
    ).toEqual([]);
  });

  it("refuses a select-all, whatever its count", () => {
    const [action] = traceListDeleteActions({
      projectId: "project-1",
      pickedIds: ["t-9"],
      selectAll: true,
      selectAllCount: 41,
      canDelete: true,
    });

    expect(action.label).toBe("Delete 41 traces");
    expect(action.disabled).toBe(true);
    expect(action.disabledReason).toMatch(/Deselect 'all'/);
  });

  it("is disabled, with the notice, for a Viewer", () => {
    const [action] = traceListDeleteActions({
      projectId: "project-1",
      pickedIds: ["t-1"],
      canDelete: false,
    });

    expect(action.disabled).toBe(true);
    expect(action.disabledReason).toBe(TRACE_DELETE_NOTICE);
  });
});
