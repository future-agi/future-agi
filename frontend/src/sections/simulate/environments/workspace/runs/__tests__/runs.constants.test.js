import { describe, expect, it } from "vitest";

import {
  STATUS_META,
  LIVE_STATUSES,
  formatQueuePosition,
  formatWaitDuration,
  runStateFor,
} from "../runs.constants";

describe("STATUS_META", () => {
  it("gives the header's mixed-result Completed the same role as a finished run", () => {
    expect(STATUS_META.completed.role).toBe(STATUS_META.finished.role);
  });

  it("keeps an all-failed run in the danger role", () => {
    expect(STATUS_META.failed.role).toBe("danger");
  });
});

describe("runStateFor", () => {
  it("shows a run whose calls are done but still scoring as Grading, not Running", () => {
    expect(runStateFor("evaluating")).toBe("grading");
    expect(STATUS_META.grading.label).toBe("Grading");
  });

  it("reads a stopped run as Stop requested until the agent's side confirms it, then Stopped", () => {
    expect(runStateFor("cancelling", { status: "requested" })).toBe(
      "stop_requested",
    );
    expect(runStateFor("cancelled", { status: "requested" })).toBe(
      "stop_requested",
    );
    expect(runStateFor("cancelled", { status: "confirmed" })).toBe("stopped");
    expect(STATUS_META.stop_requested.label).toBe("Stop requested");
    expect(STATUS_META.stopped.label).toBe("Stopped");
  });

  it("shows Stop not confirmed in amber and Cleanup failed in red", () => {
    expect(runStateFor("cancelled", { status: "unconfirmed" })).toBe(
      "stop_unconfirmed",
    );
    expect(STATUS_META.stop_unconfirmed).toEqual({
      role: "warning",
      label: "Stop not confirmed",
    });
    expect(runStateFor("cancelled", { status: "cleanup_failed" })).toBe(
      "cleanup_failed",
    );
    expect(STATUS_META.cleanup_failed.role).toBe("danger");
  });

  it("keeps Cancelled for a stopped run with no stop record, and ignores a stop on a live run", () => {
    expect(runStateFor("cancelled", null)).toBe("cancelled");
    expect(runStateFor("running", { status: "requested" })).toBe("running");
  });

  it("maps an all-errored completed run with zero connected calls to error", () => {
    expect(
      runStateFor("completed", null, {
        errored: 2,
        passed: 0,
        failed: 0,
        connectedCalls: 0,
      }),
    ).toBe("error");
    expect(
      runStateFor("completed", null, {
        errored: 2,
        passed: 0,
        failed: 0,
        connectedCalls: 1,
      }),
    ).toBe("finished");
    expect(
      runStateFor("completed", null, {
        errored: 1,
        passed: 1,
        failed: 0,
        connectedCalls: 0,
      }),
    ).toBe("finished");
  });

  it("maps failed or cancelled timed-out runs to timed_out ahead of stop status", () => {
    expect(runStateFor("failed", null, null, "timed_out")).toBe("timed_out");
    expect(
      runStateFor("cancelled", { status: "confirmed" }, null, "timed_out"),
    ).toBe("timed_out");
    expect(STATUS_META.timed_out).toEqual({
      role: "danger",
      label: "Timed out",
    });
  });

  it("maps queued and running runs with capacityQueue waiting_for_capacity without breaking timed_out", () => {
    const waiting = {
      state: "waiting_for_capacity",
      position: 3,
      reason: "platform_capacity",
    };
    expect(runStateFor("pending", null, null, null, waiting)).toBe(
      "waiting_for_capacity",
    );
    expect(runStateFor("running", null, null, null, waiting)).toBe(
      "waiting_for_capacity",
    );
    expect(runStateFor("failed", null, null, "timed_out", waiting)).toBe(
      "timed_out",
    );
    expect(
      runStateFor("cancelled", { status: "confirmed" }, null, null, waiting),
    ).toBe("stopped");
    expect(STATUS_META.waiting_for_capacity).toEqual({
      role: "warning",
      label: "Waiting for capacity",
    });
    expect(LIVE_STATUSES.includes("waiting_for_capacity")).toBe(true);
  });
});

describe("formatQueuePosition", () => {
  it.each([
    [1, "1st in line"],
    [2, "2nd in line"],
    [3, "3rd in line"],
    [4, "4th in line"],
    [11, "11th in line"],
    [12, "12th in line"],
    [13, "13th in line"],
    [21, "21st in line"],
    [22, "22nd in line"],
    [23, "23rd in line"],
  ])("formats %i as %s", (pos, expected) => {
    expect(formatQueuePosition(pos)).toBe(expected);
  });
});

describe("formatWaitDuration", () => {
  it.each([
    [1, "1 second"],
    [45, "45 seconds"],
    [60, "1 minute"],
    [900, "15 minutes"],
    [3599, "1 hour"],
    [3600, "1 hour"],
    [5400, "1 hour 30 minutes"],
    [7199, "2 hours"],
    [7200, "2 hours"],
  ])("formats %i seconds as %s", (seconds, expected) => {
    expect(formatWaitDuration(seconds)).toBe(expected);
  });

  it.each([null, undefined, Number.NaN, 0, -5, "bad"])(
    "returns null for invalid duration %p",
    (raw) => {
      expect(formatWaitDuration(raw)).toBeNull();
    },
  );
});
