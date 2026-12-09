import { describe, expect, it } from "vitest";

import { NewTaskValidationSchema } from "../validation";

// A saved task as the Details tab hands it to the form.
const saved = (runCondition) => ({
  name: "Nightly checks",
  project: "project-1",
  spansLimit: 100,
  samplingRate: 100,
  evalsDetails: [{ id: "eval-1" }],
  startDate: "2026-01-01T00:00:00.000Z",
  endDate: "2026-01-02T00:00:00.000Z",
  runType: "continuous",
  run_condition: runCondition,
});

const issuePaths = (result) =>
  result.success ? [] : result.error.issues.map((i) => i.path.join("."));

describe("the saved task's optional Run only when fields", () => {
  it("accept the null a task with no upstream condition holds", () => {
    const result = NewTaskValidationSchema().safeParse(
      saved({
        task_id: null,
        eval_config_id: null,
        operator: null,
        value: null,
      }),
    );
    expect(issuePaths(result)).toEqual([]);
    expect(result.success).toBe(true);
  });

  it("accept an absent condition", () => {
    expect(NewTaskValidationSchema().safeParse(saved(undefined)).success).toBe(
      true,
    );
    expect(NewTaskValidationSchema().safeParse(saved(null)).success).toBe(true);
  });

  it("still refuse a condition with only one upstream field set", () => {
    const result = NewTaskValidationSchema().safeParse(
      saved({
        task_id: "task-9",
        eval_config_id: null,
        operator: null,
        value: null,
      }),
    );
    expect(result.success).toBe(false);
    expect(issuePaths(result).some((p) => p.startsWith("run_condition"))).toBe(
      true,
    );
  });
});
