import { describe, expect, it } from "vitest";

import {
  SimulateApiHarnessJobsCancelResponse,
  SimulateApiHarnessJobsListResponseItem,
  SimulateApiHarnessJobsReadResponse,
} from "src/generated/api-contracts/api.zod";

describe.each([
  ["list", SimulateApiHarnessJobsListResponseItem],
  ["read", SimulateApiHarnessJobsReadResponse],
  ["cancel", SimulateApiHarnessJobsCancelResponse],
])("harness job %s stage output", (_, response) => {
  const { data } = response.shape.stage_outputs.element.shape;

  it.each([
    [{ nested: [true, null] }],
    [[{ scenario_key: "a" }]],
    ["text"],
    [1.5],
    [false],
    [null],
  ])("preserves %j", (value) => {
    expect(data.parse(value)).toEqual(value);
  });

  it("requires data and rejects nested non-JSON values", () => {
    expect(data.safeParse(undefined).success).toBe(false);
    expect(data.safeParse({ invalid: undefined }).success).toBe(false);
  });
});
