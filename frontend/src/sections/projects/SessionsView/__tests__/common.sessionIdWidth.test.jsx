import { describe, it, expect } from "vitest";

import { getSessionListColumnDef } from "../common";

// A session id is usually a 36-character UUID (or a similar slug) rendered at
// 12px in a nowrap/ellipsis cell. At 200px it was cut to
// "support-conversation-0-..." at 1440, so the only row identifier was
// unreadable. 320px fits a full UUID plus the cell's inline padding.
const FULL_ID_WIDTH = 320;

describe("getSessionListColumnDef session_id width", () => {
  it("gives the Session Id column room for a full id", () => {
    const def = getSessionListColumnDef({
      id: "session_id",
      name: "Session Id",
      isVisible: true,
    });
    expect(def.minWidth).toBeGreaterThanOrEqual(FULL_ID_WIDTH);
    expect(def.width).toBeGreaterThanOrEqual(FULL_ID_WIDTH);
  });

  it("keeps the other session columns at their existing width", () => {
    const def = getSessionListColumnDef({
      id: "first_message",
      name: "First Message",
      isVisible: true,
    });
    expect(def.minWidth).toBe(200);
    expect(def.width).toBeUndefined();
  });
});
