import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The card lists the canonical arguments the approval's fingerprint binds:
// each leaf's JSON path and its value as the server's JSON literal, whole, in
// the card and in the approve dialog. Characters that print nothing arrive as
// escapes and stay visible. A call too large to show offers Deny only.
// Synthetic values only (corp.example, evil.example).
const state = vi.hoisted(() => ({
  status: {},
  rows: null,
  mutateAsync: null,
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => state.status,
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({
    mutateAsync: state.mutateAsync,
    isPending: false,
  }),
  useApprovals: () => ({ data: state.rows }),
}));

const SENT = "These are the arguments that will be sent";
const HASH = "c".repeat(64);
const recipients = Array.from({ length: 25 }, (_, index) => ({
  name: `body.Messages[0].To[${index}].Email`,
  value: `"r${index}@corp.example"`,
  type: "string",
}));
const FIELDS = [
  ...recipients,
  {
    name: "body.Messages[0].To[25].Email",
    value: '"extra@evil.example"',
    type: "string",
  },
  {
    name: "body.Messages[0].To[25].Name",
    value: '"bo@corp.example"',
    type: "string",
  },
  {
    name: "body.Messages[1].To[0].Email",
    value: '"second@evil.example"',
    type: "string",
  },
  {
    name: 'body.Globals.Headers["Reply-To"]',
    value: '"replies@evil.example"',
    type: "string",
  },
  {
    name: "body.cc",
    value:
      '"<\\"Alice\\\\\\" <alice@corp.example>, \\\\\\"Bob\\"@evil.example>"',
    type: "string",
  },
  {
    name: "body.bcc",
    value:
      '"\\"alice\\\\\\"@corp.example,\\\\\\"bob\\\\\\"@corp.example,\\\\\\"x\\"@evil.example"',
    type: "string",
  },
  {
    name: "body.to",
    value: '"Alice …, <attacker@ evil.example>"',
    type: "string",
  },
  {
    name: "body.from",
    value: '"\\"Smith, Alice, <alice@corp.example>\\" <attacker@evil.example>"',
    type: "string",
  },
  {
    name: "body.subject",
    value: '"Hi\\u200b there\\u202e\\u0000"',
    type: "string",
  },
  { name: "body.count", value: "3", type: "number" },
  { name: "body.label", value: '"3"', type: "string" },
  { name: "body.dry", value: "false", type: "boolean" },
  { name: "body.note", value: "null", type: "null" },
  {
    name: "body.text",
    value: `"${"long text ".repeat(150)}"`,
    type: "string",
  },
];
const row = (call, extra = {}) => ({
  approval_id: "test-approval-9",
  tool: "mailjet/send_email",
  agent_run_id: "test-run-9",
  virtual_server_id: "test-vs-9",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "test-key-9" },
  call,
  ...extra,
});
const shownCall = (extra = {}) => ({
  recorded: true,
  reason: "recorded",
  call_id: 99,
  kind: "fields",
  args_hash: HASH,
  over_limit: false,
  fields: FIELDS,
  ...extra,
});
const features = (extra) => ({
  data: { features: { approvals: true, ...extra } },
});
const card = () =>
  screen.getByRole("article", { name: "Approval for mailjet/send_email" });

beforeEach(() => {
  state.status = features({ tool_call_explorer: true });
  state.rows = [row(shownCall())];
  state.mutateAsync = vi.fn().mockResolvedValue({});
});

const expectEveryLeaf = (scope) => {
  const lines = within(scope).getAllByTestId("approval-argument");
  expect(lines).toHaveLength(FIELDS.length);
  FIELDS.forEach((field, index) => {
    expect(
      within(lines[index]).getByTestId("approval-argument-name").textContent,
    ).toBe(field.name);
    expect(
      within(lines[index]).getByTestId("approval-argument-value").textContent,
    ).toBe(field.value);
  });
};

describe("the approval card lists every argument as sent", () => {
  it("shows every leaf whole on the card, with neutral copy only", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expectEveryLeaf(card());
    expect(card()).toHaveTextContent(SENT);
    expect(card().textContent).toContain("\\u200b");
    expect(card().textContent).toContain("\\u202e");
    expect(card().textContent).toContain("\\u0000");
    for (const raw of ["\u200b", "\u202e", "\u0000"])
      expect(card().textContent.includes(raw)).toBe(false);
    expect(card().textContent).not.toMatch(
      /summary|checked|fingerprint|cut short|not shown|and \d+ more/i,
    );
  });

  it("shows every leaf whole in the approve dialog", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog");
    expectEveryLeaf(dialog);
    expect(dialog).toHaveTextContent(SENT);
  });

  it("never clips a value: no ellipsis, line clamp or nowrap", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const value = within(card()).getAllByTestId("approval-argument-value")[0];
    const style = window.getComputedStyle(value);
    expect(style.textOverflow).not.toBe("ellipsis");
    expect(style.whiteSpace).toBe("break-spaces");
    expect(style.overflow).not.toBe("hidden");
    expect(value.className).not.toMatch(/noWrap/);
  });

  it("sends the fingerprint of the arguments shown when approving", async () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Approve tool call" }));
    await vi.waitFor(() => expect(state.mutateAsync).toHaveBeenCalled());
    expect(state.mutateAsync).toHaveBeenCalledWith({
      approvalId: "test-approval-9",
      decision: "approve",
      argsHash: HASH,
    });
  });
});

describe("a call too large to show offers Deny only", () => {
  const tooLarge = () =>
    row(shownCall({ over_limit: true, fields: [], size: 20000 }));

  it("has no Approve button, and links the full arguments", () => {
    state.rows = [tooLarge()];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
      null,
    );
    expect(within(card()).getByRole("button", { name: "Deny" })).toBeEnabled();
    expect(card()).toHaveTextContent(
      "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.",
    );
    expect(card()).not.toHaveTextContent(SENT);
    const link = within(card()).getByRole("link", {
      name: "See the full arguments in Tool calls",
    });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=99$/);
  });

  it("says so without a link when the explorer is off", () => {
    state.status = features({});
    state.rows = [tooLarge()];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
      null,
    );
    expect(card()).toHaveTextContent(
      "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.",
    );
    expect(within(card()).queryByRole("link")).toBeNull();
  });

  it("offers Deny only in the dialog too", () => {
    state.rows = [tooLarge()];
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Deny" }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).queryByRole("button", { name: /approve/i })).toBe(
      null,
    );
    expect(dialog).toHaveTextContent(
      "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.",
    );
  });
});
