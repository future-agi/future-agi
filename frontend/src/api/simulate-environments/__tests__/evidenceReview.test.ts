import { describe, expect, it } from "vitest";

import { parseSessionObserveListResponse } from "src/api/project/observe-contracts";
import { toObserveRow } from "../evidenceReview";

// One row of the Observe session list (list_sessions) as the picker reads it.
// When a message could not be read in full the row lists its side under
// `content_unavailable`, and that message holds only the stored, shortened
// preview (tracer/views/trace_session.py).
const SESSION_ID = "6f1d2c3b-4a5e-4f70-8b9c-0d1e2f3a4b5c";
const PREVIEW = "Where is my refund? I ordered it on the";

const sessionRow = (overrides: Record<string, unknown> = {}) => ({
  session_id: SESSION_ID,
  session_name: null,
  first_message: "Where is my\n  refund?",
  start_time: "2026-11-29T10:00:00Z",
  duration: 42,
  total_traces_count: 3,
  ...overrides,
});

const previewRow = (overrides: Record<string, unknown> = {}) =>
  sessionRow({
    first_message: PREVIEW,
    content_unavailable: ["first_message"],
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

  it("with its name when the first message is only a preview", () => {
    const row = toObserveRow(
      "session",
      previewRow({ session_name: "Refund chat" }),
    );
    expect(row.title).toBe("Refund chat");
    expect(JSON.stringify(row)).not.toContain(PREVIEW);
  });

  it.each([
    ["no name", null],
    ["an empty name", ""],
  ])(
    "with its id when the first message is only a preview and it has %s",
    (_, sessionName) => {
      const row = toObserveRow(
        "session",
        previewRow({ session_name: sessionName }),
      );
      expect(row.title).toBe(SESSION_ID);
      expect(JSON.stringify(row)).not.toContain(PREVIEW);
    },
  );

  it("with the row id when a preview has no session id or name", () => {
    const row = toObserveRow(
      "session",
      previewRow({ session_id: undefined, id: "session-row-7" }),
    );
    expect(row.title).toBe("session-row-7");
    expect(row.id).toBe("session-row-7");
  });

  it("keeps the first message when only the last message is a preview", () => {
    const row = toObserveRow(
      "session",
      sessionRow({ content_unavailable: ["last_message"] }),
    );
    expect(row.title).toBe("Where is my refund?");
  });

  it.each([
    ["absent", undefined],
    ["null", null],
    ["a string", "first_message"],
    ["an unknown side", ["bogus"]],
  ])(
    "keeps the first message when content_unavailable is %s",
    (_, contentUnavailable) => {
      const row = toObserveRow(
        "session",
        sessionRow({ content_unavailable: contentUnavailable }),
      );
      expect(row.title).toBe("Where is my refund?");
    },
  );

  it("keeps the rest of the row and leaves the source row untouched", () => {
    const source = previewRow({ session_name: "Refund chat" });
    const before = previewRow({ session_name: "Refund chat" });
    expect(toObserveRow("session", source)).toEqual({
      id: SESSION_ID,
      title: "Refund chat",
      startedAt: "2026-11-29T10:00:00Z",
      durationMs: 42000,
      traces: 3,
      failed: false,
    });
    expect(source).toEqual(before);
  });

  it("keeps the marker through the generated session-list parse", () => {
    const result = parseSessionObserveListResponse({
      status: true,
      result: {
        metadata: { total_rows: 1 },
        table: [previewRow()],
        config: [],
      },
    });
    const rows = result.table.map((row: Record<string, unknown>) =>
      toObserveRow("session", row),
    );
    expect(rows.map((row: { title: string }) => row.title)).toEqual([
      SESSION_ID,
    ]);
    expect(JSON.stringify(rows)).not.toContain(PREVIEW);
  });
});

describe("toObserveRow titles traces and calls as before", () => {
  it("a trace by its name, whatever content is unavailable", () => {
    const row = toObserveRow("trace", {
      trace_id: "trace-1",
      trace_name: "checkout",
      content_unavailable: ["input", "output"],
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
