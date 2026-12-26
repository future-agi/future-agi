import { describe, expect, it } from "vitest";
import { carryUserDetailDateWindow } from "../userDetailDateWindow";

const SESSION_WINDOW = JSON.stringify({
  dateFilter: ["2026-11-02 00:00:00", "2026-11-09 23:59:59"],
  dateOption: "7D",
});
const TRACE_WINDOW = JSON.stringify({
  dateFilter: ["2026-11-01 00:00:00", "2026-11-08 23:59:59"],
  dateOption: "7D",
});
const SPAN_WINDOW = JSON.stringify({
  dateFilter: ["2026-10-15 00:00:00", "2026-10-30 23:59:59"],
  dateOption: "Custom",
});

describe("carryUserDetailDateWindow", () => {
  it.each(["sessions", "traces", null])(
    "copies all three date keys from userTab=%s",
    (userTab) => {
      const current = new URLSearchParams({
        sessionDateFilter: SESSION_WINDOW,
        primaryTraceDateFilter: TRACE_WINDOW,
        primarySpanDateFilter: SPAN_WINDOW,
      });
      if (userTab !== null) current.set("userTab", userTab);

      const next = carryUserDetailDateWindow(
        new URLSearchParams({ userTab: "traces" }),
        current,
      );

      expect(next.get("sessionDateFilter")).toBe(SESSION_WINDOW);
      expect(next.get("primaryTraceDateFilter")).toBe(TRACE_WINDOW);
      expect(next.get("primarySpanDateFilter")).toBe(SPAN_WINDOW);
    },
  );

  it.each(["view-123", "unknown-tab"])(
    "does not copy date keys from userTab=%s",
    (userTab) => {
      const current = new URLSearchParams({
        userTab,
        sessionDateFilter: SESSION_WINDOW,
        primaryTraceDateFilter: TRACE_WINDOW,
        primarySpanDateFilter: SPAN_WINDOW,
      });

      const next = carryUserDetailDateWindow(
        new URLSearchParams({ userTab: "traces" }),
        current,
      );

      expect(next.has("sessionDateFilter")).toBe(false);
      expect(next.has("primaryTraceDateFilter")).toBe(false);
      expect(next.has("primarySpanDateFilter")).toBe(false);
    },
  );

  it("omits missing date keys instead of writing empty values", () => {
    const current = new URLSearchParams({
      userTab: "sessions",
      sessionDateFilter: SESSION_WINDOW,
    });

    const next = carryUserDetailDateWindow(
      new URLSearchParams({ userTab: "traces" }),
      current,
    );

    expect(next.get("sessionDateFilter")).toBe(SESSION_WINDOW);
    expect(next.has("primaryTraceDateFilter")).toBe(false);
    expect(next.has("primarySpanDateFilter")).toBe(false);
  });

  it("seeds primarySpanDateFilter from primaryTraceDateFilter when landing on spans", () => {
    const current = new URLSearchParams({
      userTab: "sessions",
      sessionDateFilter: SESSION_WINDOW,
      primaryTraceDateFilter: TRACE_WINDOW,
    });

    const next = carryUserDetailDateWindow(
      new URLSearchParams({ userTab: "traces", selectedTab: "spans" }),
      current,
    );

    expect(next.get("primaryTraceDateFilter")).toBe(TRACE_WINDOW);
    expect(next.get("primarySpanDateFilter")).toBe(TRACE_WINDOW);
  });

  it("preserves an existing primarySpanDateFilter when landing on spans", () => {
    const current = new URLSearchParams({
      userTab: "sessions",
      primaryTraceDateFilter: TRACE_WINDOW,
      primarySpanDateFilter: SPAN_WINDOW,
    });

    const next = carryUserDetailDateWindow(
      new URLSearchParams({ userTab: "traces", selectedTab: "spans" }),
      current,
    );

    expect(next.get("primarySpanDateFilter")).toBe(SPAN_WINDOW);
  });
});
