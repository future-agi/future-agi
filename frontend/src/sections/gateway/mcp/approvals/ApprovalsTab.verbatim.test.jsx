import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// Every path and value reads exactly as the server sends it: the server has
// already written characters that print nothing as escapes (a literal
// backslash arrives as two backslashes, so text that spells backslash-u-200b
// reads differently from a real U+200B), and the console neither strips,
// trims, collapses nor escapes the server's escapes again, nor parses or
// shortens an address. Text, never markup.
// Synthetic values only (example.test).
const state = vi.hoisted(() => ({ rows: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { features: { approvals: true, tool_call_explorer: true } },
  }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const HASH = "a".repeat(64);
const LONG = `"${"x".repeat(1900)}"`;
// As the server's fields view writes them: the JSON path, and the value as
// its JSON literal.
const FIELDS = [
  {
    name: "message[0].to[0].email",
    value: '"Ann Example <ann@example.test>"',
  },
  { name: "message[0].to[1].email", value: '"\\"a b\\"@example.test"' },
  {
    name: "message[0].to[1].name",
    value: '"\\"Smith, Bo\\" <bo@example.test>"',
  },
  { name: "message[1].to[0].email", value: '"ann@ example.test"' },
  {
    name: "message[1].cc",
    value: '"\\"x@example.test\\" <y@other.example.test>, z@example.test"',
  },
  { name: "message[1].subject", value: '"a\\u200bb"' },
  { name: "message[1].text", value: '"Hi \\u202ethere"' },
  { name: "message[1].tag", value: '"a\\\\u200bb"' },
  { name: 'body["x\\u200by"]', value: '"key with a zero-width space"' },
  { name: 'body["x\\\\u200by"]', value: '"key with a backslash"' },
  { name: 'body["two  spaces "]', value: '"  lead, two  inside, trail  "' },
  { name: "body.lines", value: '"one\\ntwo"' },
  { name: "body.html", value: '"<b>bold</b><img src=x>"' },
  { name: "body.long", value: LONG },
  { name: "body.count", value: "3" },
  { name: "body.label", value: '"3"' },
].map((field) => ({ ...field, type: "string" }));
const ROW = {
  approval_id: "test-approval-41",
  tool: "mailjet/send_email",
  agent_run_id: "test-run-41",
  virtual_server_id: "test-vs-41",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "key-synthetic-000" },
  call: {
    recorded: true,
    reason: "recorded",
    call_id: 41,
    kind: "fields",
    args_hash: HASH,
    over_limit: false,
    fields: FIELDS,
  },
};
const card = () =>
  screen.getByRole("article", { name: "Approval for mailjet/send_email" });
const lines = (scope) =>
  within(scope)
    .getAllByTestId("approval-argument")
    .map((el) => [
      within(el).getByTestId("approval-argument-name").textContent,
      within(el).getByTestId("approval-argument-value").textContent,
    ]);
const EXPECTED = FIELDS.map((field) => [field.name, field.value]);

beforeEach(() => {
  state.rows = [ROW];
});

describe("argument paths and values read exactly as the server sends them", () => {
  it("shows every path and value verbatim on the card", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(lines(card())).toEqual(EXPECTED);
  });

  it("shows every path and value verbatim in the approve dialog", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(lines(dialog)).toEqual(EXPECTED);
  });

  it("keeps escapes as text and tells a written escape from a real one", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const text = card().textContent;
    for (const raw of ["\u200b", "\u202e"])
      expect(text.includes(raw)).toBe(false);
    const byName = Object.fromEntries(lines(card()));
    expect(byName["message[1].subject"]).toBe('"a\\u200bb"');
    expect(byName["message[1].tag"]).toBe('"a\\\\u200bb"');
    expect(byName["message[1].subject"]).not.toBe(byName["message[1].tag"]);
    expect(Object.keys(byName)).toContain('body["x\\u200by"]');
    expect(Object.keys(byName)).toContain('body["x\\\\u200by"]');
  });

  it("renders markup in a value as text", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card().querySelector("img")).toBeNull();
    expect(card().querySelector("b")).toBeNull();
  });

  it("wraps paths and values without clipping or an ellipsis", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const scope = card();
    for (const id of ["approval-argument-name", "approval-argument-value"]) {
      for (const el of within(scope).getAllByTestId(id)) {
        const style = window.getComputedStyle(el);
        expect(style.whiteSpace).toBe("break-spaces");
        expect(style.textOverflow).not.toBe("ellipsis");
        expect(style.overflow).not.toBe("hidden");
        expect(el.className).not.toMatch(/noWrap/);
      }
    }
    expect(scope.textContent).toContain(LONG);
    expect(scope.textContent).not.toContain("…");
  });
});
