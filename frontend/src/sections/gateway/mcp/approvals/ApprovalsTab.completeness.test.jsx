import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The card shows every recorded argument, every message's recipients among
// them, with neutral copy only, and links the full arguments in Tool calls.
// Nothing is counted as "not shown".
const state = vi.hoisted(() => ({ rows: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { features: { approvals: true, tool_call_explorer: true } },
  }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const SHOWN = "These are the arguments that will be sent";
const row = (call) => ({
  approval_id: "test-approval-7",
  tool: "mailjet/send_email",
  agent_run_id: "test-run-7",
  virtual_server_id: "test-vs-7",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: "f".repeat(64),
  principal: { kind: "key", key_id: "test-key-7" },
  call: {
    recorded: true,
    reason: "recorded",
    args_hash: "f".repeat(64),
    ...call,
  },
});
const card = () =>
  screen.getByRole("article", { name: "Approval for mailjet/send_email" });

beforeEach(() => {
  state.rows = [
    row({
      call_id: 77,
      kind: "fields",
      over_limit: false,
      fields: [
        {
          name: "body.Messages[0].To[0].Email",
          value: '"bo@provider.invalid"',
          type: "string",
        },
        {
          name: "body.Messages[1].To[0].Email",
          value: '"cy@provider.invalid"',
          type: "string",
        },
        {
          name: "body.Messages[2].To[0].Email",
          value: '"mallory@provider.invalid"',
          type: "string",
        },
      ],
    }),
  ];
});

describe("approval call summary completeness", () => {
  it("says the card is a summary and links the full arguments", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card();
    expect(el).toHaveTextContent(SHOWN);
    expect(el).not.toHaveTextContent(/summary|checked|cut short/i);
    const link = within(el).getByRole("link", {
      name: "See the full arguments in Tool calls",
    });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=77$/);
  });

  it("puts what is not shown first, and the recipients after it", () => {
    // Nothing is not shown: every message's recipient is a line, in order.
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).not.toHaveTextContent(/not shown/i);
    const names = within(card())
      .getAllByTestId("approval-argument-name")
      .map((el) => el.textContent);
    expect(names).toEqual([
      "body.Messages[0].To[0].Email",
      "body.Messages[1].To[0].Email",
      "body.Messages[2].To[0].Email",
    ]);
    expect(card()).toHaveTextContent(
      'body.Messages[2].To[0].Email"mallory@provider.invalid"',
    );
  });

  it("has no link when the summary names no call", () => {
    state.rows = [
      row({
        kind: "fields",
        over_limit: false,
        fields: [{ name: "dry", value: "false", type: "boolean" }],
      }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(SHOWN);
    expect(
      within(card()).queryByRole("link", {
        name: "See the full arguments in Tool calls",
      }),
    ).toBeNull();
  });
});
