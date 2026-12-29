import { describe, expect, it } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import { executionPayload } from "../TaskExecutionFields";

const TASK_ID = "11111111-1111-4111-8111-111111111111";
const PROJECT_ID = "22222222-2222-4222-8222-222222222222";
const EVAL_ID = "33333333-3333-4333-8333-333333333333";

const createBody = (extra) => ({
  project: PROJECT_ID,
  name: "Capped task",
  sampling_rate: 100,
  run_type: "continuous",
  evals: [EVAL_ID],
  ...extra,
});

const updateBody = (extra) => ({
  eval_task_id: TASK_ID,
  edit_type: "edit_rerun",
  ...extra,
});

describe("executionPayload weekly spend limit", () => {
  it.each([
    [5, { weekly_spend_limit_usd: "5" }],
    [0.25, { weekly_spend_limit_usd: "0.25" }],
    ["10", { weekly_spend_limit_usd: "10" }],
    ["", { weekly_spend_limit_usd: null }],
    [null, {}],
    [undefined, {}],
  ])("serializes %j as %j", (limit, expected) => {
    expect(executionPayload({ weekly_spend_limit_usd: limit })).toEqual(
      expected,
    );
  });

  it.each([5, ""])(
    "builds create and update bodies that pass the request contracts (%j)",
    (limit) => {
      const fields = executionPayload({ weekly_spend_limit_usd: limit });
      const create = validateContractedRequestConfig({
        url: "/tracer/eval-task/",
        method: "post",
        data: createBody(fields),
      });
      const update = validateContractedRequestConfig({
        url: "/tracer/eval-task/update_eval_task/",
        method: "patch",
        data: updateBody(fields),
      });
      expect(create).toMatchObject({ ok: true });
      expect(create.skipped).toBeUndefined();
      expect(update).toMatchObject({ ok: true });
      expect(update.skipped).toBeUndefined();
    },
  );

  it("is refused by the request contract when sent as a JSON number", () => {
    expect(
      validateContractedRequestConfig({
        url: "/tracer/eval-task/update_eval_task/",
        method: "patch",
        data: updateBody({ weekly_spend_limit_usd: 5 }),
      }).ok,
    ).toBe(false);
  });
});
