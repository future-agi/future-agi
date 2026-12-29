import { describe, expect, it } from "vitest";
import { webhookErrors } from "../task_webhook";

describe("webhookErrors", () => {
  it("accepts evalsDetails entries as evaluator objects or plain IDs", () => {
    const base = {
      webhook_url: "https://hooks.example.com/eval",
      webhook_condition: {
        eval_config_id: "cfg-1",
        operator: "fail",
        value: null,
      },
    };
    expect(
      webhookErrors({
        ...base,
        evalsDetails: [{ id: "cfg-1", name: "Helpfulness" }],
      }),
    ).toEqual({});
    expect(
      webhookErrors({
        ...base,
        evalsDetails: ["cfg-1"],
      }),
    ).toEqual({});
  });

  it("reports an error when the condition evaluator is not in evalsDetails", () => {
    const errors = webhookErrors({
      webhook_url: "https://hooks.example.com/eval",
      evalsDetails: [{ id: "cfg-2", name: "Other" }],
      webhook_condition: {
        eval_config_id: "cfg-1",
        operator: "fail",
        value: null,
      },
    });
    expect(errors["webhook_condition.eval_config_id"]).toBe(
      "Choose an evaluation on this task.",
    );
  });
});
