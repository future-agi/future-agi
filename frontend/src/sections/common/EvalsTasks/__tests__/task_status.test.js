import { describe, expect, it } from "vitest";
import { shouldPollTaskStatus } from "../task_status";

describe("shouldPollTaskStatus", () => {
  it.each([
    ["pending", "historical", true],
    ["pending", "continuous", true],
    ["PENDING", "continuous", true],
    ["running", "historical", true],
    ["RUNNING", "HISTORICAL", true],
    ["running", "continuous", false],
    ["completed", "historical", false],
    ["completed", "continuous", false],
    ["paused", "historical", false],
    ["paused", "continuous", false],
    ["failed", "historical", false],
    ["failed", "continuous", false],
  ])("returns %s for status=%s run_type=%s", (status, run_type, expected) => {
    expect(shouldPollTaskStatus({ status, run_type })).toBe(expected);
  });

  it("handles missing or empty fields safely", () => {
    expect(shouldPollTaskStatus(null)).toBe(false);
    expect(shouldPollTaskStatus(undefined)).toBe(false);
    expect(shouldPollTaskStatus({})).toBe(false);
    expect(shouldPollTaskStatus({ status: "running" })).toBe(false);
    expect(shouldPollTaskStatus({ status: "pending" })).toBe(true);
  });
});
