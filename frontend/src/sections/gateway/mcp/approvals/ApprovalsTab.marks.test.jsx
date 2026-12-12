import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The server writes combining marks (and every character that prints nothing
// or moves text) as \uXXXX escapes. Should a path or value still arrive with
// one raw, the console writes it the same way before showing it, so a mark
// can't strike through, stack on or turn into a different letter the text it
// sits on. The server's own escapes are plain ASCII text and are shown as
// they are, never escaped a second time.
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

const HASH = "b".repeat(64);
// [as it arrives, as it is shown] for each path and value.
const RAW = [
  ["to", '"a\u0338@example.test"', '"a\\u0338@example.test"'],
  ["amount", '"10\u0338.00"', '"10\\u0338.00"'],
  [
    "note",
    '"ok\u0301\u0302\u0303\u0304\u0305"',
    '"ok\\u0301\\u0302\\u0303\\u0304\\u0305"',
  ],
  ["badge", '"5\u20dd"', '"5\\u20dd"'],
  ["name", '"e\u0301"', '"e\\u0301"'],
  ["tremolo", '"a\ud834\udd67"', '"a\\ud834\\udd67"'],
  ["zero_width", '"a\u200bb"', '"a\\u200bb"'],
  ["bidi", '"Hi \u202ethere"', '"Hi \\u202ethere"'],
  ["control", '"a\u0007b"', '"a\\u0007b"'],
  ["soft_hyphen", '"a\u00adb"', '"a\\u00adb"'],
];
const RAW_KEYS = [
  ['body["k\u0301"]', 'body["k\\u0301"]'],
  ['body["x\u20dd"]["y\u0338"]', 'body["x\\u20dd"]["y\\u0338"]'],
];
// As the server already wrote them: shown unchanged.
const ESCAPED = [
  ['body["j\\u0301"]', '"a\\u0338@example.test"'],
  ['body["k\\\\u0301"]', '"a\\\\u0338b"'],
  ["plain", '"Ann Example <ann@example.test>"'],
  ["precomposed", '"\u00e9"'],
  ["count", "3"],
];
const FIELDS = [
  ...RAW.map(([name, value]) => ({ name, value })),
  ...RAW_KEYS.map(([name]) => ({ name, value: '"v"' })),
  ...ESCAPED.map(([name, value]) => ({ name, value })),
].map((field) => ({ ...field, type: "string" }));
const EXPECTED = [
  ...RAW.map(([name, , shown]) => [name, shown]),
  ...RAW_KEYS.map(([, shown]) => [shown, '"v"']),
  ...ESCAPED,
];
const ROW = {
  approval_id: "test-approval-77",
  tool: "mailjet/send_email",
  agent_run_id: "test-run-77",
  virtual_server_id: "test-vs-77",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "key-synthetic-077" },
  call: {
    recorded: true,
    reason: "recorded",
    call_id: 77,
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
const HIDDEN = /[\p{Mn}\p{Me}\p{Cc}\p{Cf}]/u;

beforeEach(() => {
  state.rows = [ROW];
});

describe("combining marks in argument paths and values", () => {
  it("writes a raw mark or hidden character as its escape on the card", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(lines(card())).toEqual(EXPECTED);
  });

  it("writes them the same way in the approve dialog", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(lines(dialog)).toEqual(EXPECTED);
  });

  it("leaves no raw mark, control or format character in a path or value", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    for (const [name, value] of lines(card())) {
      expect(HIDDEN.test(name)).toBe(false);
      expect(HIDDEN.test(value)).toBe(false);
    }
  });

  it("shows the server's escapes once, and a written escape apart from a real mark", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const byName = Object.fromEntries(lines(card()));
    expect(byName['body["j\\u0301"]']).toBe('"a\\u0338@example.test"');
    expect(byName['body["k\\\\u0301"]']).toBe('"a\\\\u0338b"');
    expect(byName.to).toBe('"a\\u0338@example.test"');
    expect(byName.name).not.toBe(byName.precomposed);
    expect(byName.precomposed).toBe('"\u00e9"');
    expect(card().textContent).not.toContain("\\\\u0338@");
  });
});
