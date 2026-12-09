import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useForm } from "react-hook-form";
import TaskExecutionFields, {
  SpendNotice,
  executionPayload,
} from "./TaskExecutionFields";
import { NewTaskValidationSchema } from "./NewTaskDrawer/validation";
import { getDefaultTaskValues } from "./common";
import { getTaskConfigSignature } from "../../tasks/taskConfigSignature";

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
  evalsDetails: [
    { id: "30000000-0000-4000-8000-000000000001", name: "Quality" },
  ],
};
function Form() {
  const { control } = useForm();
  return <TaskExecutionFields control={control} />;
}
describe("execution controls", () => {
  it("rehydrates refetched execution controls but not status-only polls", () => {
    const task = {
      name: "Task",
      weekly_spend_limit_usd: null,
      run_condition: null,
    };
    const initial = getTaskConfigSignature(task);
    expect(
      getTaskConfigSignature({ ...task, status: "running", last_run: "now" }),
    ).toBe(initial);
    expect(
      getTaskConfigSignature({ ...task, weekly_spend_limit_usd: "0.000000" }),
    ).not.toBe(initial);
    const dependent = {
      ...task,
      run_condition: { task_id: "up", eval_config_id: "cfg", operator: "fail" },
    };
    expect(getTaskConfigSignature(dependent)).not.toBe(initial);
    expect(
      getTaskConfigSignature({
        ...dependent,
        run_condition: { ...dependent.run_condition, operator: "pass" },
      }),
    ).not.toBe(getTaskConfigSignature(dependent));
  });
  it("roundtrips create and edit without losing zero, null or string equality", () => {
    const rule = {
      task_id: "upstream",
      eval_config_id: "config",
      operator: "eq",
      value: "0",
    };
    const defaults = getDefaultTaskValues({
      run_condition: rule,
      weekly_spend_limit_usd: "0.000000",
      run_type: "continuous",
    });
    const parsed = NewTaskValidationSchema().parse({
      ...base,
      run_condition: defaults.run_condition,
      weekly_spend_limit_usd: defaults.weekly_spend_limit_usd,
    });
    expect(parsed.run_condition).toEqual(rule);
    expect(parsed.weekly_spend_limit_usd).toBe(0);
    expect(executionPayload(defaults)).toEqual({
      run_condition: rule,
      weekly_spend_limit_usd: 0,
    });
    expect(
      NewTaskValidationSchema().parse({ ...base, weekly_spend_limit_usd: "" })
        .weekly_spend_limit_usd,
    ).toBeNull();
    expect(
      NewTaskValidationSchema().safeParse({
        ...base,
        weekly_spend_limit_usd: -1,
      }).success,
    ).toBe(false);
    expect(
      NewTaskValidationSchema().safeParse({
        ...base,
        run_condition: { ...rule, operator: "gt", value: "bad" },
      }).success,
    ).toBe(false);
  });
  it("offers upstream condition fields and preserves typed values", () => {
    render(<Form />);
    expect(screen.getByLabelText("Task")).toBeTruthy();
    expect(screen.getByLabelText("Evaluation")).toBeTruthy();
    expect(screen.getByLabelText("Condition")).toBeTruthy();
    expect(screen.queryByLabelText("Upstream operator")).toBeNull();
    cleanup();
    const rule = {
      task_id: "a",
      eval_config_id: "b",
      operator: "eq",
      value: "true",
    };
    expect(executionPayload({ run_condition: rule }).run_condition).toEqual({
      ...rule,
      value: true,
    });
    expect(
      executionPayload({ run_condition: { ...rule, task_id: "" } })
        .run_condition,
    ).toBeNull();
  });
  it("explains what the condition needs before a project is chosen and when Fail is selected", async () => {
    const user = userEvent.setup();
    render(<Form />);
    try {
      await user.click(screen.getByRole("button", { name: /Run condition/ }));
      const task = screen.getByLabelText("Task");
      // The short placeholder fits the field; the picker itself says why it
      // has nothing to offer before a project is chosen.
      expect(task).toHaveAttribute("placeholder", "Pick a task");
      await user.click(task);
      expect(
        await screen.findByText("Choose a project first"),
      ).toBeInTheDocument();
      await user.keyboard("{Escape}");
      const condition = screen.getByLabelText("Condition");
      expect(condition).toHaveAccessibleDescription(
        "How to compare that result with the value below.",
      );
      await user.selectOptions(condition, "fail");
      expect(condition).toHaveAccessibleDescription(
        "Run when the evaluation returns false.",
      );
      expect(screen.queryByLabelText("Value")).not.toBeInTheDocument();
    } finally {
      cleanup();
    }
  });
  it("offers an optional nonnegative weekly limit", () => {
    render(<Form />);
    // A text field with a numeric keypad (no browser spinner); the form
    // still receives a number.
    const limit = screen.getByLabelText("Weekly spend limit");
    expect(limit.getAttribute("type")).toBe("text");
    expect(limit.getAttribute("inputmode")).toBe("decimal");
    cleanup();
    expect(
      executionPayload({ weekly_spend_limit_usd: "" }).weekly_spend_limit_usd,
    ).toBeNull();
    expect(
      executionPayload({ weekly_spend_limit_usd: 0 }).weekly_spend_limit_usd,
    ).toBe(0);
  });
  it("explains the soft weekly limit and in-progress overshoot", () => {
    render(<Form />);
    try {
      expect(
        screen.getByText(
          "New evaluation runs stop once recorded spend reaches this weekly limit. Runs already in progress finish and can take spend past it. Blank means no limit. Resets Monday 00:00 UTC.",
        ),
      ).toBeTruthy();
    } finally {
      cleanup();
    }
  });
  it("omits execution controls a task never had, so existing payloads keep their shape", () => {
    expect(
      executionPayload(getDefaultTaskValues({ run_type: "continuous" })),
    ).toEqual({});
    expect(
      executionPayload({
        run_condition: {
          task_id: "",
          eval_config_id: "",
          operator: "",
          value: "",
        },
        weekly_spend_limit_usd: null,
      }),
    ).toEqual({});
    // Clearing a saved rule or limit still sends an explicit null.
    expect(
      executionPayload({
        run_condition: {
          task_id: "",
          eval_config_id: "cfg",
          operator: "eq",
          value: "true",
        },
        weekly_spend_limit_usd: "",
      }),
    ).toEqual({ run_condition: null, weekly_spend_limit_usd: null });
  });
  it("shows the limit-reached notice only when the limit is reached", () => {
    const { rerender } = render(<SpendNotice reached={false} />);
    expect(screen.queryByRole("status")).toBeNull();
    rerender(<SpendNotice reached reason="limit_reached" />);
    expect(
      screen.getByText(
        "Weekly spend limit reached. Runs already in progress may finish past the limit (resets Monday 00:00 UTC)",
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/Paused|cap/i)).toBeNull();
    cleanup();
  });
  it("does not claim the limit was reached when spend is unknown", () => {
    render(<SpendNotice reached reason="spend_unknown" />);
    expect(screen.queryByText(/limit reached/i)).toBeNull();
    expect(
      screen.getByText(
        "New runs are on hold: this week's spend could not be confirmed.",
      ),
    ).toBeTruthy();
    cleanup();
  });
});
