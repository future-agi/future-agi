import { describe, expect, it } from "vitest";

import { ModelHubEvalTemplatesDetailListResponse } from "src/generated/api-contracts/api.zod";

const choices =
  ModelHubEvalTemplatesDetailListResponse.shape.result.shape.choices;

describe("eval template detail choices", () => {
  it.each([
    [["Passed", "Failed"]],
    [[]],
    [{ Passed: 1, Failed: 0 }],
    [null],
    [undefined],
  ])("preserves %j", (value) => {
    expect(choices.parse(value)).toEqual(value);
  });

  it("rejects a scalar", () => {
    expect(choices.safeParse("Passed").success).toBe(false);
  });
});
