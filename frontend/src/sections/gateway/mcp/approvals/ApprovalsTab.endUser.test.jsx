import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// Ruling A6: an approval row reads row.end_user. The end-user value is the
// customer's own id, so it is never on-screen content: the card and dialog say
// the call is bound to one end user, and the id is only in Copy reference.
const state = vi.hoisted(() => ({ rows: [], decide: vi.fn() }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: state.decide, isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const HASH = "a".repeat(64);
const base = (extra = {}) => ({
  approval_id: "test-eu-approval-1",
  org_id: "org-1",
  virtual_server_id: "mail",
  tool: "mail/send",
  agent_run_id: "run-1",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "key-1" },
  requested_by: { key_name: "Support key" },
  call: {
    recorded: true,
    reason: "recorded",
    kind: "fields",
    args_hash: HASH,
    over_limit: false,
    fields: [{ name: "subject", value: '"weekly"', type: "string" }],
  },
  ...extra,
});

beforeEach(() => {
  state.decide.mockReset().mockResolvedValue({});
  state.rows = [];
});

describe("ApprovalsTab end user (A6)", () => {
  it("says a call is bound to one end user and keeps the id only in Copy reference", () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    state.rows = [base({ end_user: "alice@example.test" })];

    render(<ApprovalsTab gatewayId="gw" />);
    const card = screen.getByRole("article", { name: "Approval for mail/send" });
    expect(card).toHaveTextContent("Bound to one end user (in Copy reference)");
    expect(card).not.toHaveTextContent("alice@example.test");

    fireEvent.click(
      within(card).getByRole("button", { name: "Copy reference" }),
    );
    expect(writeText.mock.calls[0][0]).toContain(
      "End user ID: alice@example.test.",
    );

    fireEvent.click(within(card).getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(dialog).toHaveTextContent("Bound to one end user (in Copy reference)");
    expect(dialog).not.toHaveTextContent("alice@example.test");
  });

  it("keeps raw numeric and uuid end_user values only in Copy reference", () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const uuidId = "00000000-0000-4000-8000-000000000042";
    const numericId = "42198";
    state.rows = [
      base({ approval_id: "eu-uuid", end_user: uuidId }),
      base({ approval_id: "eu-numeric", end_user: numericId }),
    ];

    render(<ApprovalsTab gatewayId="gw" />);
    const cards = screen.getAllByRole("article");
    expect(cards).toHaveLength(2);
    for (const [index, rawId] of [uuidId, numericId].entries()) {
      expect(cards[index]).toHaveTextContent("Bound to one end user (in Copy reference)");
      expect(cards[index]).not.toHaveTextContent(rawId);

      fireEvent.click(
        within(cards[index]).getByRole("button", { name: "Copy reference" }),
      );
      expect(writeText.mock.calls[index][0]).toContain(
        `End user ID: ${rawId}.`,
      );
    }

    fireEvent.click(within(cards[0]).getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(dialog).toHaveTextContent("Bound to one end user (in Copy reference)");
    expect(dialog).not.toHaveTextContent(uuidId);
  });

  it("shows the end-user line for bound calls without their ids and omits it when unbound", () => {
    state.rows = [
      base({ approval_id: "eu-a", end_user: "cust_x" }),
      base({ approval_id: "eu-b", end_user: "cust_y" }),
      base({ approval_id: "eu-none" }),
    ];

    render(<ApprovalsTab gatewayId="gw" />);
    const cards = screen.getAllByRole("article");
    expect(cards).toHaveLength(3);
    expect(cards[0]).toHaveTextContent("Bound to one end user (in Copy reference)");
    expect(cards[1]).toHaveTextContent("Bound to one end user (in Copy reference)");
    expect(cards[0]).not.toHaveTextContent("cust_x");
    expect(cards[1]).not.toHaveTextContent("cust_y");
    expect(cards[2]).not.toHaveTextContent("Bound to one end user");
  });

  it("closes confirmation when the bound end user changes while the dialog is open", async () => {
    state.rows = [base({ approval_id: "eu-change", end_user: "cust_x" })];
    let refresh;
    const Refreshable = () => {
      const [, update] = React.useReducer((n) => n + 1, 0);
      refresh = update;
      return <ApprovalsTab gatewayId="gw" />;
    };

    render(<Refreshable />);
    fireEvent.click(screen.getByRole("button", { name: "Approve" }));
    expect(screen.getByRole("dialog")).toHaveTextContent("Bound to one end user (in Copy reference)");

    state.rows = [base({ approval_id: "eu-change", end_user: "cust_y" })];
    act(() => refresh());

    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("status")).toHaveTextContent(
      "This request changed. Review it again before deciding.",
    );
    expect(state.decide).not.toHaveBeenCalled();
  });
});
