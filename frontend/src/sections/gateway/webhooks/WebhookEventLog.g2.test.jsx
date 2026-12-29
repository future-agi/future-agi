import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within, fireEvent } from "src/utils/test-utils";
import { MockAgGrid } from "../settings/testing/agGridMock";
import WebhookEventLog from "./WebhookEventLog";

// Harness copied from WebhookEventLog.test.jsx.
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: 8 }),
}));
vi.mock("ag-grid-react", () => ({
  AgGridReact: forwardRef(function MockGrid(props, _ref) {
    return <MockAgGrid {...props} />;
  }),
}));
const mockUseWebhookEvents = vi.hoisted(() => vi.fn());
vi.mock("./hooks/useWebhooks", () => ({
  useWebhookEvents: mockUseWebhookEvents,
  useRetryWebhookEvent: () => ({ mutate: vi.fn(), isPending: false }),
}));

const NOW = new Date(2026, 10, 22, 12, 0, 0);
const TODAY = new Date(2026, 10, 22, 6, 41, 0);
const EARLIER = new Date(2026, 10, 20, 10, 0, 0);
const ISO_RAW = /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

const EVENT = {
  id: "event-1",
  webhook_name: "Ops",
  event_type: "error.occurred",
  status: "delivered",
  attempts: 1,
  max_attempts: 5,
  last_response_code: 200,
  created_at: EARLIER.toISOString(),
  last_attempt_at: TODAY.toISOString(),
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  mockUseWebhookEvents.mockReset();
  mockUseWebhookEvents.mockReturnValue({ data: [EVENT], isLoading: false });
});
afterEach(() => vi.useRealTimers());

describe("WebhookEventLog G2: ruled event times", () => {
  it("renders the Time column as a <time> with the full timestamp as title", () => {
    render(<WebhookEventLog />);
    const cell = screen
      .getAllByRole("gridcell")
      .find((c) => c.getAttribute("data-col") === "created_at");
    const time = within(cell).getByText("Nov 20, 10:00 AM");
    expect(time.tagName).toBe("TIME");
    expect(time).toHaveAttribute("dateTime", EARLIER.toISOString());
    expect(time.getAttribute("title")).toBeTruthy();
    expect(time.getAttribute("title")).not.toBe("Nov 20, 10:00 AM");
  });

  it("renders the open delivery's created and last-attempt times as <time>, never raw ISO", () => {
    render(<WebhookEventLog />);
    fireEvent.click(screen.getByRole("row"));
    const dialog = screen.getByRole("dialog");
    const times = Array.from(dialog.querySelectorAll("time"));
    const texts = times.map((t) => t.textContent);
    expect(texts).toContain("Nov 20, 10:00 AM");
    expect(texts).toContain("06:41 AM");
    for (const t of times) expect(t.getAttribute("title")).toBeTruthy();
    expect(dialog.textContent).not.toMatch(ISO_RAW);
  });

  it("shows Not attempted, not a time, when there was no attempt", () => {
    mockUseWebhookEvents.mockReturnValue({
      data: [{ ...EVENT, last_attempt_at: null }],
      isLoading: false,
    });
    render(<WebhookEventLog />);
    fireEvent.click(screen.getByRole("row"));
    expect(
      within(screen.getByRole("dialog")).getByText("Not attempted"),
    ).toBeInTheDocument();
  });
});
