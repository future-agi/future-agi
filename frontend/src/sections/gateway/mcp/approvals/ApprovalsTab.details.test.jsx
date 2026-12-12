import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The approval API returns the tool, the run, the virtual server, the
// argument fingerprint and the requesting principal, never the arguments. The
// card leads with what a reviewer reads, says the gateway keeps no arguments,
// and keeps the hashes and IDs behind Copy reference, in the card and out of
// the decision dialog.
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

const HASH = "f".repeat(64);
const IDS = [HASH, "test-r2-key", "test-r2-run", "test-r2-vs"];
beforeEach(() => {
  state.rows = [
    {
      approval_id: "test-r2-approval",
      tool: "mailgun/send_message",
      agent_run_id: "test-r2-run",
      virtual_server_id: "test-r2-vs",
      status: "pending",
      requested_at: "2026-01-01T00:00:00Z",
      expires_at: "2099-01-01T00:00:00Z",
      args_hash: HASH,
      principal: { kind: "key", key_id: "test-r2-key" },
    },
  ];
});

it("says the gateway keeps no arguments and keeps the fingerprint and IDs behind Copy reference on a card that wraps", () => {
  render(<ApprovalsTab gatewayId="gw" />);
  const card = screen.getByRole("article", {
    name: "Approval for mailgun/send_message",
  });
  expect(card).toHaveTextContent(
    "The gateway keeps a fingerprint of this call's arguments, not the arguments themselves.",
  );
  for (const value of IDS) expect(card).not.toHaveTextContent(value);
  expect(
    within(card).getByRole("button", { name: /copy reference/i }),
  ).toBeInTheDocument();
  expect(card).toHaveStyle({ overflowWrap: "anywhere" });
});

it("names the tool in the deny dialog and shows no fingerprint or ID there", () => {
  render(<ApprovalsTab gatewayId="gw" />);
  fireEvent.click(screen.getByRole("button", { name: "Deny" }));
  const dialog = screen.getByRole("dialog", { name: "Deny tool call?" });
  expect(dialog).toHaveTextContent("mailgun/send_message");
  for (const value of IDS) expect(dialog).not.toHaveTextContent(value);
});
