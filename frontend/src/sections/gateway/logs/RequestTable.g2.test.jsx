import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import RequestTable from "./RequestTable";

vi.mock("ag-grid-react", () => import("./__tests__/fakeAgGrid"));

const STARTED = new Date(2026, 4, 21, 10, 1, 0, 42);

const mockState = {
  data: {
    results: [
      {
        id: "log-row-id",
        request_id: "request-1",
        model: "gpt-4o-mini",
        provider: "openai",
        status_code: 200,
        latency_ms: 456,
        cost: "0.001000",
        started_at: STARTED.toISOString(),
        metadata: null,
      },
    ],
    count: 1,
  },
  isLoading: false,
  error: null,
  refetch: vi.fn(),
};
vi.mock("./hooks/useRequestLogs", () => ({ default: () => mockState }));

const baseProps = {
  filters: {},
  setFilter: vi.fn(),
  setFilters: vi.fn(),
  onSelectLog: vi.fn(),
  onClearFilters: vi.fn(),
};

// The Logs row time is the ruled event time ("10:01 AM" today, "May 21, 10:01
// AM" otherwise, no milliseconds) in a <time> whose title is the full
// timestamp, never raw ISO.
describe("RequestTable row time (G2)", () => {
  it("renders the Logs row time as a <time> with the instant and a full-timestamp title", () => {
    render(<RequestTable {...baseProps} />);
    const row = within(
      within(screen.getByTestId("ag-grid")).getAllByRole("row")[1],
    );
    const time = row.getByText(/10:01 AM/);
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("dateTime", STARTED.toISOString());
    expect(time.getAttribute("title")).toMatch(/2026/);
    expect(time.getAttribute("title")).toMatch(/10:01/);
    expect(time.getAttribute("title")).not.toMatch(/\d{4}-\d{2}-\d{2}T/);
  });
});
