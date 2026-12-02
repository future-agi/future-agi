import { describe, expect, it } from "vitest";

import {
  SimulateCallExecutionsReadResponse,
  SimulateV3CallExecutionDetailResponse,
} from "src/generated/api-contracts/api.zod";

const timelineFields = {
  reported_duration_ms: true,
  text_timeline_source: true,
};

describe.each([
  ["v3 call detail", SimulateV3CallExecutionDetailResponse],
  ["call execution detail", SimulateCallExecutionsReadResponse],
])("generated %s timeline fields", (_name, response) => {
  const timeline = response.pick(timelineFields);

  it.each([
    // A hosted receipt with no usable duration and a call without a text timeline.
    [null, null],
    [null, "hosted_receipt"],
    [11000, "alk_result"],
    [0, "hosted_receipt"],
  ])("accepts duration %s from source %s", (duration, source) => {
    const fields = {
      reported_duration_ms: duration,
      text_timeline_source: source,
    };
    expect(timeline.parse(fields)).toEqual(fields);
  });

  it("still accepts a response that omits both fields", () => {
    expect(timeline.parse({})).toEqual({});
  });

  it("rejects values of the wrong type", () => {
    expect(timeline.safeParse({ reported_duration_ms: "11000" }).success).toBe(
      false,
    );
    expect(timeline.safeParse({ text_timeline_source: 1 }).success).toBe(false);
  });

  it("declares both fields nullable and optional on the response itself", () => {
    for (const field of Object.keys(timelineFields)) {
      expect(response.shape[field].isNullable()).toBe(true);
      expect(response.shape[field].isOptional()).toBe(true);
    }
  });
});
