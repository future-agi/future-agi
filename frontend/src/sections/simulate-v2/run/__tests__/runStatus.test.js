import { describe, it, expect } from "vitest";
import { runStatus } from "../runStatus";

describe("runStatus", () => {
  it("maps a known status", () => {
    expect(runStatus({ status: "cancelled" })).toBe("Stopped");
    expect(runStatus({ status: "passed", finishedAt: 1 })).toBe("Finished");
  });
  it("shows an unknown status as its own name", () => {
    expect(runStatus({ status: "timed_out", finishedAt: 1 })).toBe("Timed out");
  });
  it("reads a finished run with no status as Finished", () => {
    expect(runStatus({ finishedAt: 1700000000000 })).toBe("Finished");
  });
});
