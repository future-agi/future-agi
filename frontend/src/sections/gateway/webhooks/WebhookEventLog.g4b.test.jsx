import React, { forwardRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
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
const mockRetryMutate = vi.hoisted(() => vi.fn());
vi.mock("./hooks/useWebhooks", () => ({
  useWebhookEvents: mockUseWebhookEvents,
  useRetryWebhookEvent: () => ({
    mutateAsync: (id) =>
      new Promise((onSuccess, onError) =>
        mockRetryMutate(id, { onSuccess, onError }),
      ),
  }),
}));

const ROWS = [
  {
    id: "d-1",
    webhook: "w-1",
    webhook_name: "Ops pager",
    event_type: "budget.exceeded",
    status: "failed",
    attempts: 3,
    max_attempts: 5,
    last_response_code: 500,
    last_error: "Receiver unavailable",
    created_at: "2026-10-20T09:41:05.120Z",
    payload: { request_id: "req-1" },
  },
  {
    id: "d-2",
    webhook: "w-1",
    webhook_name: "Ops pager",
    event_type: "test",
    status: "delivered",
    attempts: 1,
    max_attempts: 5,
    last_response_code: 204,
    created_at: "2026-10-20T09:42:05.120Z",
    payload: {},
  },
];

const original = window.matchMedia;
function setNarrow(narrow) {
  window.matchMedia = vi.fn((query) => ({
    matches: narrow && /max-width:\s*639/.test(query),
    media: query,
    onchange: null,
    addListener: () => {},
    removeListener: () => {},
    addEventListener: () => {},
    removeEventListener: () => {},
    dispatchEvent: () => false,
  }));
}

beforeEach(() => {
  mockUseWebhookEvents.mockReset();
  mockRetryMutate.mockClear();
  mockUseWebhookEvents.mockReturnValue({ data: ROWS, isLoading: false });
  setNarrow(true);
});
afterEach(() => {
  window.matchMedia = original;
});

describe("Webhook deliveries stacked cards below 640px (G-4)", () => {
  it("renders each delivery as a card, not the grid", () => {
    render(<WebhookEventLog />);
    expect(screen.queryByTestId("ag-grid")).not.toBeInTheDocument();
    const list = screen.getByRole("list", { name: /deliveries/i });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);
  });

  it("leads with the event, then status, webhook, time, attempts, response and error", () => {
    render(<WebhookEventLog />);
    const [first, second] = screen.getAllByRole("listitem");
    expect(first.textContent.indexOf("Budget exceeded")).toBe(0);
    const card = within(first);
    expect(card.getByText("Failed")).toBeInTheDocument();
    expect(first).toHaveTextContent("Ops pager");
    expect(first).toHaveTextContent(/3 attempts/);
    expect(first).toHaveTextContent(/500/);
    expect(card.getByText("Receiver unavailable")).toBeInTheDocument();
    expect(first.querySelector("time")).not.toBeNull();
    // no error line when there is no error
    expect(within(second).getByText("Test")).toBeInTheDocument();
    expect(second).toHaveTextContent(/1 attempt\b/);
    expect(second).not.toHaveTextContent("—");
  });

  it("opens the delivery drawer on tap, with Retry still there", async () => {
    render(<WebhookEventLog />);
    await userEvent.click(
      within(screen.getAllByRole("listitem")[0]).getByText("Budget exceeded"),
    );
    const drawer = within(screen.getByRole("dialog"));
    expect(drawer.getByText("Receiver unavailable")).toBeInTheDocument();
    await userEvent.click(drawer.getByRole("button", { name: "Try again" }));
    expect(mockRetryMutate).toHaveBeenCalledWith("d-1", expect.anything());
  });

  it("opens the drawer from the keyboard", async () => {
    render(<WebhookEventLog />);
    within(screen.getAllByRole("listitem")[1]).getByRole("button").focus();
    await userEvent.keyboard("{Enter}");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("does not crash on a cold load (no rows yet)", () => {
    mockUseWebhookEvents.mockReturnValue({ data: undefined, isLoading: true });
    render(<WebhookEventLog />);
    expect(screen.queryByRole("list", { name: /deliveries/i })).toBeNull();
  });

  it("keeps the empty state", () => {
    mockUseWebhookEvents.mockReturnValue({ data: [], isLoading: false });
    render(<WebhookEventLog />);
    expect(screen.getByText("No deliveries yet")).toBeInTheDocument();
  });

  it("keeps the error state", () => {
    mockUseWebhookEvents.mockReturnValue({
      data: undefined,
      isLoading: false,
      error: new Error("x"),
    });
    render(<WebhookEventLog />);
    expect(screen.getByText("Couldn't load deliveries")).toBeInTheDocument();
  });

  it("keeps the grid at 640px and wider", () => {
    setNarrow(false);
    render(<WebhookEventLog />);
    expect(screen.getByTestId("ag-grid")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: /deliveries/i })).toBeNull();
  });
});
