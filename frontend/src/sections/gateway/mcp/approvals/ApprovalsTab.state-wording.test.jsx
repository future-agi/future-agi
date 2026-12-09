import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { formatEventTime } from "../../utils/eventTime";
import { renderMcp } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({ rows: [], mutateAsync: vi.fn() }));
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
  useApprovalDecision: () => ({
    isPending: false,
    mutateAsync: state.mutateAsync,
  }),
  useApprovals: () => ({ data: state.rows }),
}));

const DECIDED_AT = "2026-01-15T20:19:00Z";
const EXPIRED_AT = "2026-01-15T20:33:00Z";
const HASH = "a".repeat(64);
const CALL = {
  recorded: true,
  reason: "recorded",
  approvable: true,
  args_hash: HASH,
  fields: [{ name: "body.note", value: '"Walk sample"' }],
};
const approval = (extra) => ({
  approval_id: "walk-approval",
  tool: "mock/send_message",
  status: "pending",
  requested_at: "2026-01-15T20:18:00Z",
  expires_at: "2099-01-15T20:33:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "walk-key" },
  call: CALL,
  ...extra,
});
const tab = <ApprovalsTab gatewayId="walk-gateway" />;
const card = () => within(screen.getByRole("article"));

beforeEach(() => {
  state.rows = [approval()];
  state.mutateAsync.mockClear();
});

const APPROVED_LABEL = "Approved · runs only when the agent calls again";

it.each([
  ["without a matched retry", {}],
  [
    "with a matched retry",
    { used_call: { call_id: 31, outcome: "success", recorded: false } },
  ],
])("explains retry behavior for an approved request %s", (_scenario, extra) => {
  state.rows = [approval({ status: "approved", ...extra })];
  renderMcp(tab);
  expect(card().getByText(APPROVED_LABEL)).toBeVisible();
  expect(card().queryByText(/not sent yet/i)).not.toBeInTheDocument();
});

it("keeps the Used status distinct from Approved", () => {
  state.rows = [approval({ status: "used" })];
  renderMcp(tab);
  expect(card().getByText("Used")).toBeVisible();
  expect(card().queryByText(APPROVED_LABEL)).not.toBeInTheDocument();
});

it.each([
  ["Approve", "denied", "Approve tool call"],
  ["Deny", "approved", "Deny request"],
])(
  "shows who made the %s dialog's concurrent %s decision",
  (action, status, confirm) => {
    const view = renderMcp(tab);
    fireEvent.click(card().getByRole("button", { name: action }));
    state.rows = [
      approval({
        status,
        decided_at: DECIDED_AT,
        decided_by_name: "Avery Walk",
        decided_by: "walk-hidden-actor-id",
      }),
    ];
    view.rerender(<ApprovalsTab gatewayId="walk-gateway" />);

    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveAccessibleDescription(
      new RegExp(
        `^This request was ${status} by Avery Walk at ${formatEventTime(DECIDED_AT)}\\s*\\.$`,
      ),
    );
    expect(dialog).not.toHaveTextContent("walk-hidden-actor-id");
    const confirmButton = within(dialog).getByRole("button", { name: confirm });
    expect(confirmButton).toBeDisabled();
    fireEvent.click(confirmButton);
    expect(state.mutateAsync).not.toHaveBeenCalled();
  },
);

it("shows the decision and time when there is no display name", () => {
  const view = renderMcp(tab);
  fireEvent.click(card().getByRole("button", { name: "Approve" }));
  state.rows = [
    approval({
      status: "approved",
      decided_at: DECIDED_AT,
      decided_by: "walk-hidden-actor-id",
    }),
  ];
  view.rerender(<ApprovalsTab gatewayId="walk-gateway" />);
  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveAccessibleDescription(
    new RegExp(
      `^This request was approved at ${formatEventTime(DECIDED_AT)}\\s*\\.$`,
    ),
  );
  expect(dialog).not.toHaveTextContent("walk-hidden-actor-id");
});

it("shows when the open request expired without attributing it to an earlier decider", () => {
  const view = renderMcp(tab);
  fireEvent.click(card().getByRole("button", { name: "Approve" }));
  state.rows = [
    approval({
      status: "expired",
      expires_at: EXPIRED_AT,
      decided_at: DECIDED_AT,
      decided_by_name: "Avery Walk",
    }),
  ];
  view.rerender(<ApprovalsTab gatewayId="walk-gateway" />);

  const dialog = screen.getByRole("dialog");
  expect(dialog).toHaveAccessibleDescription(
    new RegExp(
      `^This request expired at ${formatEventTime(EXPIRED_AT)}\\s*\\.$`,
    ),
  );
  expect(
    within(dialog).getByRole("button", { name: "Approve tool call" }),
  ).toBeDisabled();
});

it("explains the review size limit and how to ask for a smaller request", () => {
  state.rows = [
    approval({
      call: { ...CALL, over_limit: true, approvable: false, fields: [] },
    }),
  ];
  renderMcp(tab);
  expect(card().getByTestId("approval-call-summary")).toHaveTextContent(
    "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.",
  );
  expect(
    card().queryByRole("button", { name: "Approve" }),
  ).not.toBeInTheDocument();
  expect(card().getByRole("button", { name: "Deny" })).toBeEnabled();
});

it("points to Require approval in Virtual servers when there are no requests", () => {
  state.rows = [];
  renderMcp(tab);
  expect(screen.getByText("No approval requests")).toBeVisible();
  const link = screen.getByRole("link", { name: "Virtual servers" });
  expect(link).toHaveAttribute("href", "/dashboard/gateway/mcp?tab=virtual");
  expect(link.parentElement).toHaveTextContent("Require approval");
  expect(link.parentElement).toHaveTextContent(
    "Requests appear here when an agent calls a tool that needs approval.",
  );
});
