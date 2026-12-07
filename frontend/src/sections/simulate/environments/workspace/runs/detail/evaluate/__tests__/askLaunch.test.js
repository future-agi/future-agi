import { describe, expect, it } from "vitest";

import {
  forgetLaunchKey,
  isRetryable,
  launchKeyOf,
  mayHaveStarted,
  markAnswered,
  markUnanswered,
  unansweredOn,
} from "../askLaunch";

describe("launchKeyOf", () => {
  it("gives one request on one run the same key until it is forgotten", () => {
    const first = launchKeyOf("key-run-1", '{"q":1}');
    expect(first).toEqual(expect.any(String));
    expect(launchKeyOf("key-run-1", '{"q":1}')).toBe(first);

    forgetLaunchKey("key-run-1", '{"q":1}');
    expect(launchKeyOf("key-run-1", '{"q":1}')).not.toBe(first);
  });

  it("gives another request, or another run, its own key", () => {
    const one = launchKeyOf("key-run-2", '{"q":1}');
    expect(launchKeyOf("key-run-2", '{"q":2}')).not.toBe(one);
    expect(launchKeyOf("key-run-3", '{"q":1}')).not.toBe(one);
  });
});

describe("unansweredOn", () => {
  it("holds a run whose launch got no answer until one of its launches is answered", () => {
    expect(unansweredOn("doubt-run-1")).toBe(false);
    markUnanswered("doubt-run-1");
    expect(unansweredOn("doubt-run-1")).toBe(true);
    expect(unansweredOn("doubt-run-2")).toBe(false);
    markAnswered("doubt-run-1");
    expect(unansweredOn("doubt-run-1")).toBe(false);
  });
});

describe("mayHaveStarted", () => {
  it.each([
    ["no answer came back", { message: "Network Error" }, true],
    ["the server failed", { statusCode: 502, code: "bad_gateway" }, true],
    ["the server refused it", { statusCode: 409, code: "cost_changed" }, false],
    ["too many requests", { statusCode: 429, code: "throttled" }, false],
    ["a field error", { statusCode: 400, code: "invalid" }, false],
  ])("%s: %s", (_, failure, expected) => {
    expect(mayHaveStarted(failure)).toBe(expected);
  });
});

describe("isRetryable", () => {
  it.each([
    ["no answer came back", { message: "Network Error" }, true],
    ["the server failed", { statusCode: 500, code: "server_error" }, true],
    ["too many requests", { statusCode: 429, code: "throttled" }, true],
    [
      "parts not readable yet",
      { statusCode: 409, code: "evidence_unavailable" },
      true,
    ],
    [
      "the evaluator is missing",
      { statusCode: 409, code: "AGENT_EVALUATOR_UNAVAILABLE" },
      false,
    ],
    ["a field error", { statusCode: 400, code: "invalid" }, false],
  ])("%s", (_, failure, expected) => {
    expect(isRetryable(failure)).toBe(expected);
  });
});
