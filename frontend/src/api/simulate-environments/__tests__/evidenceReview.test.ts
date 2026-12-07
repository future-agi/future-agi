import { describe, expect, it } from "vitest";

import { parseSessionObserveListResponse } from "src/api/project/observe-contracts";
import { toObserveRow } from "../evidenceReview";

// The title the picker shows for a session. A first message listed under
// `content_unavailable` holds only the stored preview, so it never becomes
// the title: the session's name does, else its id.

const SESSION = "5e551011-0000-4000-8000-000000000001";
const PREVIEW = "Where is my refund? I ordered it on the";

// One row of the session list, as list_sessions answers it.
const sessionRow = (overrides: Record<string, unknown> = {}) => ({
  session_id: SESSION,
  session_name: null,
  first_message: "Where is my\n  refund?",
  start_time: "2026-11-29T10:00:00Z",
  duration: 42,
  total_traces_count: 3,
  ...overrides,
});

describe("toObserveRow for a session", () => {
  it("titles the row with its first message, on one line", () => {
    expect(toObserveRow("session", sessionRow()).title).toBe(
      "Where is my refund?",
    );
  });

  it("titles a row whose first message is only a preview with its name", () => {
    const row = toObserveRow(
      "session",
      sessionRow({
        session_name: "Refund chat",
        first_message: PREVIEW,
        content_unavailable: ["first_message"],
      }),
    );
    expect(row.title).toBe("Refund chat");
  });

  it("titles it with its id when the session has no name", () => {
    const row = toObserveRow(
      "session",
      sessionRow({
        first_message: PREVIEW,
        content_unavailable: ["first_message"],
      }),
    );
    expect(row.title).toBe(SESSION);
  });

  it("keeps the first message as the title when only the last is a preview", () => {
    const row = toObserveRow(
      "session",
      sessionRow({ content_unavailable: ["last_message"] }),
    );
    expect(row.title).toBe("Where is my refund?");
  });

  it("reads the marker the session list sends through its generated parse", () => {
    const result = parseSessionObserveListResponse({
      status: true,
      result: {
        metadata: { total_rows: 1 },
        table: [
          sessionRow({
            first_message: PREVIEW,
            content_unavailable: ["first_message"],
          }),
        ],
        config: [],
      },
    });
    const rows = result.table as Record<string, unknown>[];
    expect(rows.map((row) => toObserveRow("session", row).title)).toEqual([
      SESSION,
    ]);
  });
});
