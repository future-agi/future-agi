import { describe, expect, it } from "vitest";
import { NewTaskValidationSchema } from "../NewTaskDrawer/validation";

const base = {
  name: "Task",
  project: "project",
  runType: "continuous",
  rowType: "spans",
  samplingRate: 100,
  spansLimit: "",
  filters: [],
  startDate: "2026-11-01",
  endDate: "2026-11-02",
  evalsDetails: [{ id: "30000000-0000-4000-8000-000000000001", name: "Q" }],
};

describe("Only run when: error messages", () => {
  it("asks for the evaluation in plain words, without Upstream", () => {
    const parsed = NewTaskValidationSchema().safeParse({
      ...base,
      run_condition: {
        task_id: "task-1",
        eval_config_id: "",
        operator: "fail",
        value: null,
      },
    });
    expect(parsed.success).toBe(false);
    const messages = parsed.error.issues
      .filter((issue) => issue.path[0] === "run_condition")
      .map((issue) => issue.message);
    expect(messages).toContain("Choose an evaluation.");
    messages.forEach((message) => expect(message).not.toMatch(/upstream/i));
  });
});
