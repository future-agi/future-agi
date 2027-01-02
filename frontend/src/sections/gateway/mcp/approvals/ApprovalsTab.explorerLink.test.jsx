import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The card links the stored call's full arguments in Tool calls only when the
// tool-call explorer is on (features.tool_call_explorer, the capability that
// enables the Tool calls tab). With it off, or while the status is unread or
// failed, the card keeps its arguments and offers no link to a tab that cannot
// open. The same holds for the card's "Open in Tool calls" link to the call the
// agent made with a used approval.
const state = vi.hoisted(() => ({ status: {}, rows: null }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => state.status,
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({
    data: state.rows ?? [
      {
        approval_id: "test-approval-5",
        tool: "mailjet/send_email",
        agent_run_id: "test-run-5",
        virtual_server_id: "test-vs-5",
        status: "pending",
        requested_at: "2026-01-01T00:00:00Z",
        expires_at: "2099-01-01T00:00:00Z",
        args_hash: "a".repeat(64),
        principal: { kind: "key", key_id: "test-key-5" },
        call: {
          recorded: true,
          reason: "recorded",
          args_hash: "a".repeat(64),
          call_id: 55,
          kind: "fields",
          over_limit: false,
          fields: [{ name: "dry", value: "false", type: "boolean" }],
        },
      },
    ],
  }),
}));

const LINK = "See the full arguments in Tool calls";
const SHOWN = "These are the arguments that will be sent";
const features = (extra) => ({
  data: { features: { approvals: true, ...extra } },
});
const card = () =>
  screen.getByRole("article", { name: "Approval for mailjet/send_email" });

beforeEach(() => {
  state.status = features({});
  state.rows = null;
});

describe("approval card link to Tool calls follows the explorer", () => {
  it("links the full arguments when the explorer is on", () => {
    state.status = features({ tool_call_explorer: true });
    render(<ApprovalsTab gatewayId="gw" />);
    const link = within(card()).getByRole("link", { name: LINK });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=55$/);
  });

  it.each([
    ["absent", {}],
    ["false", { tool_call_explorer: false }],
    ["not exactly true", { tool_call_explorer: "true" }],
  ])("has no link when the explorer is %s", (_label, extra) => {
    state.status = features(extra);
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(SHOWN);
    expect(within(card()).queryByRole("link", { name: LINK })).toBeNull();
  });

  it("has no link while the status is still loading", () => {
    state.status = {
      ...features({ tool_call_explorer: true }),
      isLoading: true,
    };
    render(<ApprovalsTab gatewayId="gw" />);
    expect(within(card()).queryByRole("link", { name: LINK })).toBeNull();
  });
});

const USED_LINK = "Open in Tool calls";
const usedRow = {
  approval_id: "test-approval-6",
  tool: "mailjet/send_email",
  agent_run_id: "test-run-6",
  virtual_server_id: "test-vs-6",
  status: "used",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  decided_by_name: "Grace Hopper",
  decided_at: "2026-01-01T00:01:00Z",
  args_hash: "b".repeat(64),
  principal: { kind: "key", key_id: "test-key-6" },
  used_call: {
    call_id: 66,
    outcome: "success",
    recorded: true,
    message_id: "<test-6@mj.example.test>",
  },
};

describe("used approval's link to Tool calls follows the explorer", () => {
  beforeEach(() => {
    state.rows = [usedRow];
  });

  it("links the call the agent made when the explorer is on", () => {
    state.status = features({ tool_call_explorer: true });
    render(<ApprovalsTab gatewayId="gw" />);
    const link = within(card()).getByRole("link", { name: USED_LINK });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=66$/);
  });

  it.each([
    ["absent", {}],
    ["false", { tool_call_explorer: false }],
    ["not exactly true", { tool_call_explorer: "true" }],
  ])("has no used-call link when the explorer is %s", (_label, extra) => {
    state.status = features(extra);
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent("The agent made this call afterwards");
    expect(card()).toHaveTextContent("Message ID: <test-6@mj.example.test>");
    expect(within(card()).queryByRole("link", { name: USED_LINK })).toBeNull();
  });

  it("has no used-call link while the status is still loading", () => {
    state.status = {
      ...features({ tool_call_explorer: true }),
      isLoading: true,
    };
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent("The agent made this call afterwards");
    expect(within(card()).queryByRole("link", { name: USED_LINK })).toBeNull();
  });

  it("has no used-call link once the status read has failed", () => {
    state.status = {
      ...features({ tool_call_explorer: true }),
      isError: true,
    };
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.queryByRole("link", { name: USED_LINK })).toBeNull();
  });
});
