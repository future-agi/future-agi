import React from "react";
import { screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderMcp } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({ rows: [], error: null }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({}),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovals: () => ({
    data: state.rows,
    isLoading: state.rows === undefined && !state.error,
    isError: Boolean(state.error),
    error: state.error,
  }),
  useApprovalDecision: () => ({}),
}));

const approvalId = "aB3_-".repeat(30);
const routeWithApproval = (id) =>
  `/dashboard/gateway/mcp?tab=approvals&approval=${encodeURIComponent(id)}`;
const route = routeWithApproval(approvalId);
const unavailable = "This approval is not available.";
const rows = [
  { approval_id: "approval-fixture-03", tool: "another_tool" },
  { approval_id: approvalId, tool: "send_message" },
].map((row) => ({
  ...row,
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: "a".repeat(64),
  principal: { kind: "key", key_id: "test-key" },
}));
const scrollIntoView = vi.fn();
const originalScroll = Object.getOwnPropertyDescriptor(
  HTMLElement.prototype,
  "scrollIntoView",
);

beforeEach(() => {
  state.rows = rows;
  state.error = null;
  scrollIntoView.mockClear();
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: scrollIntoView,
  });
});
afterEach(() => {
  if (originalScroll) {
    Object.defineProperty(
      HTMLElement.prototype,
      "scrollIntoView",
      originalScroll,
    );
  } else {
    delete HTMLElement.prototype.scrollIntoView;
  }
});

describe("linked approval cards", () => {
  it("marks and scrolls to only the matching card even when it loads later", () => {
    state.rows = undefined;
    const view = renderMcp(<ApprovalsTab gatewayId="gw-1" />, { route });
    expect(scrollIntoView).not.toHaveBeenCalled();
    expect(screen.queryByText(unavailable)).not.toBeInTheDocument();
    state.rows = rows;
    view.rerender(<ApprovalsTab gatewayId="gw-1" />);
    const match = screen.getByRole("article", {
      name: "Approval for send_message",
    });
    const other = screen.getByRole("article", {
      name: "Approval for another_tool",
    });
    expect(screen.queryByText(unavailable)).not.toBeInTheDocument();
    expect(match).toHaveAttribute("data-linked-approval", "true");
    expect(match).toHaveStyle({ outline: "2px solid" });
    expect(other).not.toHaveAttribute("data-linked-approval");
    expect(scrollIntoView.mock.contexts).toEqual([match]);
    view.rerender(<ApprovalsTab gatewayId="gw-1" />);
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("shows only the linked-approval notice when the id does not match", () => {
    state.rows = rows.slice(0, 1);
    renderMcp(<ApprovalsTab gatewayId="gw-1" />, { route });
    expect(screen.getByText(unavailable)).toBeVisible();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
    expect(screen.queryByText(approvalId)).not.toBeInTheDocument();
    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it.each(["approval-fixture/02", ""])(
    "shows the same notice for a malformed id: %j",
    (id) => {
      // Even a legacy row with the malformed id must not be linked or shown.
      state.rows = [{ ...rows[1], approval_id: id }];
      renderMcp(<ApprovalsTab gatewayId="gw-1" />, {
        route: routeWithApproval(id),
      });
      expect(screen.getByText(unavailable)).toBeVisible();
      expect(screen.queryByRole("article")).not.toBeInTheDocument();
      if (id) expect(screen.queryByText(id)).not.toBeInTheDocument();
      expect(scrollIntoView).not.toHaveBeenCalled();
    },
  );

  it("keeps the list refusal text without showing cached approval details", () => {
    state.error = {
      statusCode: 403,
      message: "Organization membership is required.",
    };
    renderMcp(<ApprovalsTab gatewayId="gw-1" />, { route });
    expect(
      screen.getByText(
        "Approval state could not be refreshed. Decisions are disabled until Refresh succeeds.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(unavailable)).not.toBeInTheDocument();
    expect(screen.queryByRole("article")).not.toBeInTheDocument();
    expect(scrollIntoView).not.toHaveBeenCalled();
  });
});
