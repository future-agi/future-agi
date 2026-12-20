import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestDetailDrawer from "./RequestDetailDrawer";
import * as logDates from "./logDates";

// Dates A13/X-3: the drawer heading's event time is the ruled absolute
// EventTime (a <time> with the full timestamp as its title). No age, no
// millisecond string; relative time is for freshness only.

const detail = vi.hoisted(() => ({
  state: { data: null, isLoading: false, error: null, refetch: () => {} },
}));
vi.mock("./hooks/useRequestDetail", () => ({ default: () => detail.state }));
vi.mock("../guardrails/FeedbackWidget", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayPageHidden: () => false,
}));

// 2026-11-24 12:00 local: "today" is Nov 24, 2026.
const NOW = new Date(2026, 10, 24, 12, 0, 0);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
});
afterEach(() => vi.useRealTimers());

const logAt = (date) => ({
  id: "log-1",
  request_id: "01M74YH0111AAH49XKQWGW0PJA",
  model: "gpt-4o-mini",
  resolved_model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  latency_ms: 590,
  started_at: date.toISOString(),
  input_tokens: 23,
  output_tokens: 50,
  total_tokens: 73,
  cost: "0.000013",
  metadata: {},
  attempts: [],
  billing: {},
  agent: {},
  routing: {},
});

const open = (date) => {
  const log = logAt(date);
  detail.state = {
    data: { result: log },
    isLoading: false,
    error: null,
    refetch: () => {},
  };
  return render(<RequestDetailDrawer open logId={log.id} onClose={vi.fn()} />);
};

const timeFor = (date) =>
  document.querySelector(`time[datetime="${date.toISOString()}"]`);

describe("Request drawer heading time (G2b)", () => {
  it.each([
    ["today", new Date(2026, 10, 24, 6, 41, 12, 370), "06:41 AM"],
    [
      "another day this year",
      new Date(2026, 10, 20, 10, 0, 7, 450),
      "Nov 20, 10:00 AM",
    ],
    [
      "another year",
      new Date(2025, 10, 20, 10, 0, 7, 450),
      "Nov 20, 2025, 10:00 AM",
    ],
  ])(
    "reads %s as an absolute <time> with the full timestamp as its title",
    (_name, date, text) => {
      open(date);
      const time = timeFor(date);
      expect(time).not.toBeNull();
      expect(time).toHaveTextContent(text);
      expect(time.textContent).toBe(text);
      // The full timestamp: the year and the seconds, no age, no milliseconds.
      const title = time.getAttribute("title");
      expect(title).toContain(String(date.getFullYear()));
      expect(title).toContain(
        `:${String(date.getSeconds()).padStart(2, "0")} `,
      );
      expect(title).not.toMatch(/ago|just now|\.\d{3}/);
    },
  );

  it("shows no relative text and no millisecond string anywhere in the drawer", () => {
    const date = new Date(2026, 10, 24, 9, 0, 31, 370);
    open(date);
    expect(document.body.textContent).not.toMatch(/\bago\b|just now/i);
    expect(screen.queryByText(/31\.370/)).toBeNull();
    expect(document.body.textContent).not.toMatch(/\(.*ago.*\)/);
  });
});

describe("logDates feeds no relative text to the screen (G2b)", () => {
  it("has no relativeLogTime, and exactLogTime (which ended in the age) is gone", () => {
    expect(logDates.relativeLogTime).toBeUndefined();
    expect(logDates.exactLogTime).toBeUndefined();
  });

  it("keeps formatLogTime for the dense log table's sub-second cell", () => {
    expect(logDates.formatLogTime(new Date(2026, 9, 20, 15, 40, 5, 514))).toBe(
      "Oct 20 15:40:05.514",
    );
  });
});
