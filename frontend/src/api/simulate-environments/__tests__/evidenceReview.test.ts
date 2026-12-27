import { describe, expect, it } from "vitest";

import { toObserveRow } from "../evidenceReview";

// One row of the Observe session list (list_sessions) as the picker reads it.
const SESSION_ID = "6f1d2c3b-4a5e-4f70-8b9c-0d1e2f3a4b5c";

const sessionRow = (overrides: Record<string, unknown> = {}) => ({
  session_id: SESSION_ID,
  session_name: null,
  first_message: "Where is my\n  refund?",
  start_time: "2026-11-29T10:00:00Z",
  duration: 42,
  total_traces_count: 3,
  ...overrides,
});

describe("toObserveRow titles a session", () => {
  it("with its first message on one line", () => {
    expect(toObserveRow("session", sessionRow())).toEqual({
      id: SESSION_ID,
      title: "Where is my refund?",
      startedAt: "2026-11-29T10:00:00Z",
      durationMs: 42000,
      traces: 3,
      failed: false,
    });
  });
});

describe("toObserveRow titles traces and calls as before", () => {
  it("a trace by its name", () => {
    const row = toObserveRow("trace", {
      trace_id: "trace-1",
      trace_name: "checkout",
    });
    expect(row.title).toBe("checkout");
  });

  it("a call by the caller's number, else the customer's name", () => {
    const byNumber = toObserveRow("call", {
      trace_id: "call-1",
      phone_number: "+15550100",
    });
    const byName = toObserveRow("call", {
      trace_id: "call-2",
      customer_name: "Ada",
    });
    expect([byNumber.title, byName.title]).toEqual(["+15550100", "Ada"]);
  });
});
