import React, { forwardRef } from "react";
import source from "./WebhookEventLog.jsx?raw";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import { MockAgGrid } from "../settings/testing/agGridMock";
import WebhookEventLog from "./WebhookEventLog";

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

const EVENT = {
  id: "event-1",
  webhook_name: "Ops",
  event_type: "error.occurred",
  status: "delivered",
  attempts: 1,
  max_attempts: 5,
  last_response_code: 200,
  created_at: new Date(2026, 10, 20, 10).toISOString(),
  payload: { request_id: "req-1" },
};

beforeEach(() => {
  mockUseWebhookEvents.mockReset();
  mockUseWebhookEvents.mockReturnValue({ data: [EVENT], isLoading: false });
});

describe("WebhookEventLog r5g2", () => {
  it("column minimum widths fit a 1440 grid", () => {
    const mins = [...source.matchAll(/^\s+minWidth: (\d+),/gm)]
      .map((m) => Number(m[1]))
      .slice(0, 7);
    expect(mins.length).toBe(7);
    expect(mins.reduce((a, b) => a + b, 0)).toBeLessThanOrEqual(1100);
  });

  it("error state offers Try again", () => {
    mockUseWebhookEvents.mockReturnValue({
      data: undefined,
      isLoading: false,
      error: new Error("boom"),
      refetch: vi.fn(),
    });
    render(<WebhookEventLog />);
    expect(screen.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("drawer buttons are not compact", () => {
    render(<WebhookEventLog />);
    fireEvent.click(screen.getByRole("row"));
    for (const name of ["Show payload", "Copy reference"]) {
      const b = screen.getByRole("button", { name });
      expect(b.className).not.toMatch(/Small/);
    }
  });

  it("status filter uses the badge nouns", () => {
    render(<WebhookEventLog />);
    fireEvent.mouseDown(screen.getByLabelText("Status"));
    expect(
      screen.getByRole("option", { name: "Queued or failed, will try again" }),
    ).toBeVisible();
    expect(screen.getByRole("option", { name: "Gave up" })).toBeVisible();
    expect(screen.queryByText(/Pending includes/)).toBeNull();
  });

  it("empty tile has a one-line description and a Send a test action", () => {
    mockUseWebhookEvents.mockReturnValue({ data: [], isLoading: false });
    const onOpenEndpoints = vi.fn();
    render(<WebhookEventLog onOpenEndpoints={onOpenEndpoints} />);
    expect(screen.getByText("No deliveries yet")).toBeVisible();
    expect(screen.queryByText(/Tests rejected before sending/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Send a test" }));
    expect(onOpenEndpoints).toHaveBeenCalled();
  });
});
