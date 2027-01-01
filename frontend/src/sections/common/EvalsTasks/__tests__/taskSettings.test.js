import { describe, expect, it } from "vitest";
import {
  executionErrors,
  executionPayload,
  withoutFieldName,
} from "../task_execution";
import {
  conditionToForm,
  webhookErrors,
  webhookPayload,
} from "../task_webhook";
import { spendNoticeText } from "../TaskExecutionFields";
import { NewTaskValidationSchema } from "../NewTaskDrawer/validation";

const rule = (operator, value) => ({
  task_id: "task-up",
  eval_config_id: "cfg-up",
  operator,
  value,
});

describe("what a task save sends for its run condition and limit", () => {
  it("leaves out what was never set", () => {
    expect(executionPayload({})).toEqual({});
    expect(
      executionPayload({
        weekly_spend_limit_usd: null,
        run_condition: { task_id: "", eval_config_id: "", operator: "" },
      }),
    ).toEqual({});
  });

  it("clears a limit and a condition that were emptied", () => {
    expect(
      executionPayload({
        weekly_spend_limit_usd: "",
        run_condition: { ...rule("gt", "0.5"), task_id: "" },
      }),
    ).toEqual({ weekly_spend_limit_usd: null, run_condition: null });
    expect(
      executionPayload({
        run_condition_saved: true,
        run_condition: {
          task_id: "",
          eval_config_id: "",
          operator: "",
          value: "",
        },
      }),
    ).toEqual({ run_condition: null });
  });

  it.each([
    ["gt", "0.8", 0.8],
    ["eq", "true", true],
    ["eq", "5", 5],
    ["eq", '"5"', "5"],
    ["eq", "Escalate", "Escalate"],
    ["eq", "[1]", "[1]"],
    ["fail", "0.8", null],
  ])("sends %s %s as %s", (operator, typed, sent) => {
    expect(
      executionPayload({ run_condition: rule(operator, typed) }).run_condition,
    ).toEqual({
      task_id: "task-up",
      eval_config_id: "cfg-up",
      operator,
      value: sent,
    });
  });

  // Opening a task and saving it unchanged must not change its rule.
  it.each([0.8, 0, true, false, "Escalate", "5", "true", null])(
    "gives a saved value %s back as it was",
    (value) => {
      const saved = rule(value === null ? "fail" : "eq", value);
      expect(
        executionPayload({ run_condition: conditionToForm(saved) })
          .run_condition,
      ).toEqual(saved);
    },
  );

  it("sends neither a condition nor a webhook with a session task", () => {
    const data = {
      rowType: "sessions",
      weekly_spend_limit_usd: "5",
      run_condition: rule("gt", "0.8"),
      webhook_url: "https://hooks.example.com/a",
      webhook_condition: { eval_config_id: "cfg-1", operator: "fail" },
    };
    expect({ ...executionPayload(data), ...webhookPayload(data) }).toEqual({
      weekly_spend_limit_usd: "5",
    });
    expect({ ...executionErrors(data), ...webhookErrors(data) }).toEqual({});
  });
});

describe("what a task save is refused for", () => {
  const base = {
    name: "Task",
    project: "project-1",
    spansLimit: 100,
    samplingRate: 100,
    evalsDetails: [{ id: "cfg-1" }],
    startDate: "2026-01-01",
    endDate: "2026-01-02",
    runType: "continuous",
    rowType: "spans",
    filters: [],
  };
  const refusals = (extra) => {
    const result = NewTaskValidationSchema().safeParse({ ...base, ...extra });
    return result.success
      ? {}
      : Object.fromEntries(
          result.error.issues.map((issue) => [
            issue.path.join("."),
            issue.message,
          ]),
        );
  };

  it("passes a complete set of settings on to the request", () => {
    const parsed = NewTaskValidationSchema().parse({
      ...base,
      weekly_spend_limit_usd: "12.50",
      run_condition: rule("gt", "0.8"),
      webhook_url: " https://hooks.example.com/a ",
      webhook_condition: {
        eval_config_id: "cfg-1",
        operator: "fail",
        value: "",
      },
    });
    expect(parsed).toMatchObject({
      weekly_spend_limit_usd: "12.5",
      run_condition: rule("gt", 0.8),
      webhook_url: "https://hooks.example.com/a",
      webhook_condition: {
        eval_config_id: "cfg-1",
        operator: "fail",
        value: null,
      },
    });
  });

  it("names each unfinished field", () => {
    expect(Object.keys(refusals({ weekly_spend_limit_usd: "." }))).toEqual([
      "weekly_spend_limit_usd",
    ]);
    expect(
      Object.keys(
        refusals({
          run_condition: {
            task_id: "task-up",
            eval_config_id: "",
            operator: "",
          },
        }),
      ),
    ).toEqual(["run_condition.eval_config_id", "run_condition.operator"]);
    expect(
      Object.keys(refusals({ run_condition: rule("gt", "high") })),
    ).toEqual(["run_condition.value"]);
    expect(Object.keys(refusals({ run_condition: rule("eq", "") }))).toEqual([
      "run_condition.value",
    ]);
  });

  it.each([
    "http://hooks.example.com/a",
    "hooks.example.com",
    "https://a:b@c.d/",
  ])("refuses %s as a webhook address, as the server does", (url) => {
    const refused = refusals({
      webhook_url: url,
      webhook_condition: { eval_config_id: "cfg-1", operator: "fail" },
    });
    expect(Object.keys(refused)).toEqual(["webhook_url"]);
    expect(refused.webhook_url).toMatch(/https:\/\//);
  });

  it("wants the webhook's evaluation to be one of the task's", () => {
    expect(
      Object.keys(
        refusals({
          webhook_saved: true,
          webhook_condition: { eval_config_id: "removed", operator: "fail" },
        }),
      ),
    ).toEqual(["webhook_condition.eval_config_id"]);
  });

  it("shows a server refusal without its field name", () => {
    expect(withoutFieldName("run_condition: Choose another task.")).toBe(
      "Choose another task.",
    );
    expect(withoutFieldName("Task not found")).toBe("Task not found");
  });
});

describe("what the task page says about the spend limit", () => {
  const task = (extra) => ({
    run_type: "historical",
    status: "paused",
    spend_limit_reached: true,
    spend_limit_reason: "limit_reached",
    spend_limit_holds_rows: true,
    ...extra,
  });

  it("says nothing while the limit holds nothing back", () => {
    expect(spendNoticeText(undefined)).toBeNull();
    expect(
      spendNoticeText(
        task({ spend_limit_reached: false, spend_limit_holds_rows: false }),
      ),
    ).toBeNull();
  });

  it("tells a paused task's reader when to resume it", () => {
    expect(spendNoticeText(task())).toMatch(
      /Weekly spend limit reached.*Monday 00:00 UTC, then resume the task/,
    );
    expect(spendNoticeText(task({ spend_limit_reached: false }))).toMatch(
      /There is room again: resume the task/,
    );
    expect(spendNoticeText(task({ status: "completed" }))).toMatch(
      /re-run the task/,
    );
  });

  it("says that a continuous task goes on by itself", () => {
    expect(
      spendNoticeText(task({ run_type: "continuous", status: "running" })),
    ).toMatch(/They go on after Monday 00:00 UTC, or once you raise the limit/);
  });

  it("does not claim a limit was reached when the spend is unknown", () => {
    const text = spendNoticeText(
      task({ spend_limit_reason: "spend_unknown", run_type: "continuous" }),
    );
    expect(text).toMatch(/could not be confirmed/);
    expect(text).not.toMatch(/limit reached/i);
  });

  // The server holds rows back for an unknown charge whatever the amount is.
  it("does not advise a higher limit when the spend is unknown", () => {
    const unknown = { spend_limit_reason: "spend_unknown" };
    const texts = [
      spendNoticeText(task({ ...unknown, run_type: "continuous" })),
      spendNoticeText(task(unknown)),
      spendNoticeText(task({ ...unknown, status: "completed" })),
    ];
    expect(texts[0]).toMatch(/or once you remove the limit/);
    expect(texts[1]).toMatch(
      /Remove the limit, or wait until Monday 00:00 UTC, then resume/,
    );
    expect(texts[2]).toMatch(/Remove the limit, .* then re-run/);
    expect(texts.join(" ")).not.toMatch(/raise/i);
  });
});
