import React from "react";
import { useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import SessionExplorer from "./SessionExplorer";

// Dates A13/X-3: a session's first/last request and each request's time are
// ruled <time> elements, absolute, with the full timestamp as the title.

const mockUseSessions = vi.hoisted(() => vi.fn());
vi.mock("@tanstack/react-query", () => ({ useQuery: vi.fn() }));
vi.mock("./hooks/useSessions", () => ({ default: mockUseSessions }));
// SessionExplorer reads the gateway's config for the request-logging banner.
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
}));

const NOW = new Date(2026, 10, 24, 12, 0, 0);
const FIRST = new Date(2026, 10, 20, 10, 0, 12);
const LAST = new Date(2026, 10, 24, 6, 41, 30);
const REQUEST_AT = new Date(2025, 11, 31, 23, 59, 8);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  mockUseSessions.mockReturnValue({
    data: {
      results: [
        {
          session_id: "session-aggregate-1",
          request_count: 2,
          total_cost: "0.010000",
          total_tokens: 120,
          first_request_at: FIRST.toISOString(),
          last_request_at: LAST.toISOString(),
          error_count: 0,
          models: ["gpt-4o-mini"],
        },
      ],
      count: 1,
    },
    isLoading: false,
  });
  vi.mocked(useQuery).mockReturnValue({
    data: {
      results: [
        {
          id: "log-row-id",
          request_id: "request-detail-1",
          model: "gpt-4o-mini",
          status_code: 200,
          latency_ms: 654,
          cost: "0.003000",
          started_at: REQUEST_AT.toISOString(),
        },
      ],
    },
    isLoading: false,
  });
});
afterEach(() => vi.useRealTimers());

const timeFor = (date) =>
  document.querySelector(`time[datetime="${date.toISOString()}"]`);

describe("Logs SessionExplorer times (G2b)", () => {
  it("shows a session's first and last request as ruled <time> elements", () => {
    render(<SessionExplorer filters={{}} onRequestClick={vi.fn()} />);
    const first = timeFor(FIRST);
    const last = timeFor(LAST);
    expect(first).not.toBeNull();
    expect(last).not.toBeNull();
    expect(first.textContent).toBe("Nov 20, 10:00 AM");
    expect(last.textContent).toBe("06:41 AM");
    expect(first.getAttribute("title")).toMatch(/Nov 20, 2026, 10:00:12 AM/);
    expect(last.getAttribute("title")).toMatch(/Nov 24, 2026, 06:41:30 AM/);
    expect(document.body.textContent).not.toMatch(/\bago\b|just now/i);
  });

  it("shows a request's time in the expanded session as a ruled <time>, with the year when it is not this year", async () => {
    vi.useRealTimers();
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(NOW);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    render(<SessionExplorer filters={{}} onRequestClick={vi.fn()} />);
    await user.click(
      screen.getByRole("button", { name: /session-aggregate-1/ }),
    );
    const time = timeFor(REQUEST_AT);
    expect(time).not.toBeNull();
    expect(time.textContent).toBe("Dec 31, 2025, 11:59 PM");
    expect(time.getAttribute("title")).toMatch(/Dec 31, 2025, 11:59:08 PM/);
  });
});
