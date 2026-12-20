import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({ rows: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const row = (extra) => ({
  agent_run_id: "run-a",
  virtual_server_id: "review",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  args_hash: "a".repeat(64),
  // The arguments shown in full, so the live request offers Approve.
  call: {
    recorded: true,
    reason: "recorded",
    kind: "fields",
    args_hash: "a".repeat(64),
    over_limit: false,
    fields: [{ name: "query", value: '"example"', type: "string" }],
  },
  principal: { kind: "key", key_id: "key-a" },
  ...extra,
});

beforeEach(() => {
  // The server lists the expired requests first.
  state.rows = [
    row({
      approval_id: "old-a",
      tool: "acme__refund_payment",
      expires_at: "2020-01-01T00:00:00Z",
    }),
    row({
      approval_id: "old-b",
      tool: "acme__create_ticket",
      status: "expired",
      expires_at: "2020-01-01T00:00:00Z",
      decided_at: "2020-01-01T00:10:00Z",
      decided_by: "Alex Rivera",
    }),
    row({
      approval_id: "live",
      tool: "acme__search",
      expires_at: "2099-01-01T00:00:00Z",
    }),
  ];
});

const card = (tool) =>
  screen.getByRole("article", { name: `Approval for ${tool}` });

describe("Expired approval requests", () => {
  it("come after the active ones, in their own Expired group", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const order = screen
      .getAllByRole("article")
      .map((el) => el.getAttribute("aria-label"));
    expect(order).toEqual([
      "Approval for acme__search",
      "Approval for acme__refund_payment",
      "Approval for acme__create_ticket",
    ]);
    const group = screen.getByRole("region", { name: "Expired requests" });
    expect(
      within(group).getByRole("heading", { name: "Expired requests" }),
    ).toBeInTheDocument();
    expect(within(group).getAllByRole("article")).toHaveLength(2);
    expect(
      within(group).queryByRole("article", {
        name: "Approval for acme__search",
      }),
    ).toBeNull();
  });

  it("offer no dead Approve or Deny and are marked as expired", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    for (const tool of ["acme__refund_payment", "acme__create_ticket"]) {
      const el = card(tool);
      expect(within(el).queryByRole("button", { name: "Approve" })).toBeNull();
      expect(within(el).queryByRole("button", { name: "Deny" })).toBeNull();
      expect(within(el).getByText("Expired")).toBeInTheDocument();
      expect(el).toHaveAttribute("data-expired", "true");
    }
    const live = card("acme__search");
    expect(within(live).getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(live).not.toHaveAttribute("data-expired");
  });

  it("never says an expired request was decided", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card("acme__create_ticket").textContent).not.toMatch(/Decided by/);
  });
});
