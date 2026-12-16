import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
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

const FINGERPRINT = "a".repeat(64);
beforeEach(() => {
  state.rows = [
    {
      approval_id: "review-a",
      tool: "mock/delete_file",
      agent_run_id: "run-a",
      virtual_server_id: "review",
      status: "pending",
      requested_at: "2026-01-01T00:00:00Z",
      expires_at: "2099-01-01T00:00:00Z",
      args_hash: FINGERPRINT,
      // The arguments shown in full, so Approve is offered.
      call: {
        recorded: true,
        reason: "recorded",
        kind: "fields",
        args_hash: FINGERPRINT,
        over_limit: false,
        fields: [{ name: "path", value: '"/tmp/example.txt"', type: "string" }],
      },
      principal: {
        kind: "key",
        key_id: "key-a",
        user_id: "user-a",
        client_id: "client-a",
      },
    },
    {
      approval_id: "review-b",
      tool: "mock/read_file",
      agent_run_id: "run-b",
      virtual_server_id: "review",
      status: "pending",
      requested_at: "2026-01-01T00:00:00Z",
      expires_at: "2020-01-01T00:00:00Z",
      args_hash: "b".repeat(64),
      principal: { kind: "key", key_id: "key-b" },
    },
  ];
});

function sentences(text) {
  return text.trim().split(/(?<=[.?!])\s+(?=[A-Z])/);
}

// D4: one consequence sentence, and the action button named with the verb
// of the title.
describe("Approval confirms (D4, r6b)", () => {
  it.each([
    ["Approve", "Approve tool call?", "Approve tool call"],
    ["Deny", "Deny tool call?", "Deny request"],
  ])("%s says what happens in one sentence", (open, title, label) => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getAllByRole("button", { name: open })[0]);
    const dialog = screen.getByRole("dialog", { name: title });
    const id = dialog.getAttribute("aria-describedby");
    const body =
      (id && document.getElementById(id)) ||
      dialog.querySelector(".MuiDialogContentText-root");
    expect(body).toHaveTextContent("mock/delete_file");
    expect(sentences(body.textContent)).toHaveLength(1);
    expect(
      within(dialog).getByRole("button", { name: label }),
    ).toBeInTheDocument();
  });

  it("says try again, never retry, in the page's guidance", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(document.body.textContent).not.toMatch(/\bretry/i);
  });
});
