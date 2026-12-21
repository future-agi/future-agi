import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import { formatEventTime } from "../../utils/eventTime";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({ rows: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { features: { approvals: true, tool_call_explorer: true } },
  }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({}),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const HASH = "a".repeat(64);
const TOOL = "rest/create_item";
const DECIDED_AT = "2026-01-15T20:19:00Z";
const NAME = "Avery Morgan";
const FULL_ARGUMENTS = "See the full arguments in Tool calls";
const call = {
  recorded: true,
  reason: "recorded",
  call_id: 42,
  over_limit: false,
  args_hash: HASH,
  fields: [{ name: "body.note", value: '"some\u200btext"' }],
};
const row = (extra = {}) => ({
  approval_id: "approval-test",
  tool: TOOL,
  status: "pending",
  requested_at: "2026-01-15T20:18:00Z",
  expires_at: "2099-01-15T20:33:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "test-key" },
  call,
  ...extra,
});
const card = () =>
  screen.getByRole("article", { name: `Approval for ${TOOL}` });
const button = (name) => within(card()).queryByRole("button", { name });

beforeEach(() => {
  state.rows = [row()];
});

it("explains why the size limit leaves Deny as the only action", () => {
  state.rows = [
    row({
      call: { ...call, reason: "too_large", over_limit: true, fields: [] },
    }),
  ];
  render(<ApprovalsTab gatewayId="gw" />);
  expect(card()).not.toHaveTextContent("Pending");
  expect(within(card()).getByText("Can't approve here")).toBeInTheDocument();
  expect(card()).toHaveTextContent(
    "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.",
  );
  expect(button("Deny")).toBeEnabled();
  expect(button("Approve")).not.toBeInTheDocument();
  expect(
    within(card()).getByRole("link", { name: FULL_ARGUMENTS }),
  ).toHaveAttribute("href", expect.stringContaining("?hub=calls&sub=log&call=42"));
});

it.each([
  ["approved", "Approved"],
  ["denied", "Denied"],
  ["used", "Approved"],
])(
  "shows who decided and when on a %s card, without review actions",
  (status, label) => {
    state.rows = [
      row({ status, decided_at: DECIDED_AT, decided_by_name: NAME }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(
      `${label} by ${NAME} at ${formatEventTime(DECIDED_AT)}`,
    );
    expect(within(card()).getByText("Arguments")).toBeInTheDocument();
    expect(card()).not.toHaveTextContent(
      /before sending|will be sent|bound to/,
    );
    expect(
      within(card()).getByTestId("approval-argument-value").textContent,
    ).toBe('"some\\u200btext"');
    expect(button("Approve")).not.toBeInTheDocument();
    expect(button("Deny")).not.toBeInTheDocument();
  },
);

it("shows the decision and time without inventing a name", () => {
  state.rows = [row({ status: "denied", decided_at: DECIDED_AT })];
  render(<ApprovalsTab gatewayId="gw" />);
  expect(card()).toHaveTextContent(`Denied at ${formatEventTime(DECIDED_AT)}`);
  expect(card()).not.toHaveTextContent("Former member");
});

it("keeps review and both actions on a pending card", () => {
  render(<ApprovalsTab gatewayId="gw" />);
  expect(card()).toHaveTextContent("Review the arguments before sending");
  expect(card()).toHaveTextContent(
    "These are the arguments that will be sent.",
  );
  expect(button("Approve")).toBeEnabled();
  expect(button("Deny")).toBeEnabled();
});

it("reserves bottom clearance for the last approval card", () => {
  const { container } = render(<ApprovalsTab gatewayId="gw" />);
  expect(getComputedStyle(container.firstElementChild).paddingBottom).toBe(
    "64px",
  );
});

it("keeps approval cards away from the assistant while scrolling", () => {
  const { container } = render(<ApprovalsTab gatewayId="gw" />);
  expect(getComputedStyle(container.firstElementChild).paddingRight).toBe(
    "var(--fa-fab-gutter, 0px)",
  );
});

it.each(["light", "dark"])(
  "keeps the full arguments link accented in %s mode",
  (mode) => {
    state.rows = [row({ status: "approved" })];
    render(<ApprovalsTab gatewayId="gw" />, { mode });
    const link = within(card()).getByRole("link", { name: FULL_ARGUMENTS });
    expect(getComputedStyle(link).color).toBe("var(--ds-fg-link)");
  },
);
