import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// Approve is offered only while the arguments the approval binds are shown in
// full: the stored call is recorded and matched, under the size limit, its
// fingerprint is the request's own, and the server has not said it cannot be
// approved. Any other card offers Deny only and says why, and an approve is
// sent with the shown call's fingerprint alone. Synthetic values only.
const state = vi.hoisted(() => ({
  status: {},
  rows: null,
  mutateAsync: null,
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => state.status,
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: undefined }),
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

const HASH = "d".repeat(64);
const OTHER = "e".repeat(64);
const TOOL = "mailgun/send_message";
const SENT = "These are the arguments that will be sent";
const NOT_SHOWN =
  "This request can't be approved here because its arguments are not shown.";
const UNAVAILABLE =
  "Approving isn't available in this version yet, so this request can only be denied.";
const FINGERPRINT_ONLY =
  "The gateway keeps a fingerprint of this call's arguments, not the arguments themselves.";
const shown = (extra = {}) => ({
  recorded: true,
  reason: "recorded",
  call_id: 31,
  kind: "fields",
  args_hash: HASH,
  over_limit: false,
  fields: [{ name: "body.to", value: '"bo@example.test"', type: "string" }],
  ...extra,
});
const row = (call, extra = {}) => ({
  approval_id: "test-approval-31",
  tool: TOOL,
  agent_run_id: "test-run-31",
  virtual_server_id: "test-vs-31",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "key-synthetic-000" },
  call,
  ...extra,
});
const features = (extra) => ({
  data: { features: { approvals: true, ...extra } },
});
const card = () =>
  screen.getByRole("article", { name: `Approval for ${TOOL}` });
const approveButton = () =>
  within(card()).queryByRole("button", { name: "Approve" });

beforeEach(() => {
  state.status = features({ tool_call_explorer: true });
  state.rows = [row(shown())];
  state.mutateAsync = vi.fn().mockResolvedValue({});
});

describe("Approve is offered only for arguments shown in full", () => {
  it.each([
    ["arguments not recorded", { recorded: false, reason: "not_recorded" }],
    ["arguments not matched", { recorded: false, reason: "not_matched" }],
    ["record still on its way", { recorded: false, reason: "awaiting_record" }],
    ["recorded without a reason", shown({ reason: undefined })],
    ["the server says it cannot be approved", shown({ approvable: false })],
    ["a call with no fingerprint", shown({ args_hash: undefined })],
    ["a call with another fingerprint", shown({ args_hash: OTHER })],
    [
      "a call fingerprint that is not hex",
      shown({ args_hash: "z".repeat(64) }),
    ],
    ["a call with no argument lines", shown({ fields: undefined })],
  ])("offers Deny only, and says why, for %s", (_label, call) => {
    state.rows = [row(call)];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(approveButton()).toBeNull();
    expect(within(card()).getByRole("button", { name: "Deny" })).toBeEnabled();
    expect(card()).toHaveTextContent(NOT_SHOWN);
    expect(card()).not.toHaveTextContent(UNAVAILABLE);
    expect(card()).not.toHaveTextContent(SENT);
  });

  it("offers Deny only when over the size limit", () => {
    state.rows = [row(shown({ over_limit: true, fields: [], size: 20000 }))];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(approveButton()).toBeNull();
    expect(within(card()).getByRole("button", { name: "Deny" })).toBeEnabled();
    expect(card()).not.toHaveTextContent(SENT);
  });

  it("offers Approve when the server's approvable flag is absent and the rest holds", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(approveButton()).toBeEnabled();
    expect(card()).toHaveTextContent(SENT);
  });

  it("offers exactly one Approve and one Deny for a reviewable request", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(
      within(card()).getAllByRole("button", { name: /approve/i }),
    ).toHaveLength(1);
    expect(
      within(card()).getAllByRole("button", { name: /deny/i }),
    ).toHaveLength(1);
    fireEvent.click(approveButton());
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(
      within(dialog).getAllByRole("button", { name: /approve/i }),
    ).toHaveLength(1);
    expect(within(dialog).queryByRole("button", { name: /deny/i })).toBeNull();
  });
});

// This version keeps no record of a held call's arguments, so its requests
// come with no stored call. Approving is not offered, and the card says so
// beside Deny rather than blaming capture settings.
describe("a request with no stored call", () => {
  it("says approving isn't available in this version beside Deny, and offers no Approve", () => {
    state.rows = [row(undefined)];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(approveButton()).toBeNull();
    const deny = within(card()).getByRole("button", { name: "Deny" });
    expect(deny).toBeEnabled();
    // In the action row, where Approve would be.
    expect(within(deny.parentElement).getByText(UNAVAILABLE)).toBeVisible();
    expect(card()).toHaveTextContent(FINGERPRINT_ONLY);
    // No second reason that contradicts the first.
    expect(card()).not.toHaveTextContent(NOT_SHOWN);
    expect(card()).not.toHaveTextContent("Turn on full content capture");
    expect(card()).not.toHaveTextContent(SENT);
  });

  it("shows the note only on that request, and Approve still on one with a matching recorded call", () => {
    const NO_CALL_TOOL = "mailgun/list_messages";
    state.rows = [
      row(shown()),
      row(undefined, { approval_id: "test-approval-32", tool: NO_CALL_TOOL }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(approveButton()).toBeEnabled();
    expect(card()).toHaveTextContent(SENT);
    expect(card()).not.toHaveTextContent(UNAVAILABLE);
    const noCall = screen.getByRole("article", {
      name: `Approval for ${NO_CALL_TOOL}`,
    });
    expect(
      within(noCall).queryByRole("button", { name: "Approve" }),
    ).toBeNull();
    expect(noCall).toHaveTextContent(UNAVAILABLE);
  });

  it("keeps the deny confirmation free of the arguments-not-shown reason and sends the same deny", async () => {
    state.rows = [row(undefined)];
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Deny" }));
    const dialog = screen.getByRole("dialog", { name: "Deny tool call?" });
    expect(dialog).toHaveTextContent(FINGERPRINT_ONLY);
    expect(dialog).not.toHaveTextContent(NOT_SHOWN);
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Deny request" }),
    );
    await vi.waitFor(() =>
      expect(state.mutateAsync).toHaveBeenCalledExactlyOnceWith({
        approvalId: "test-approval-31",
        decision: "deny",
      }),
    );
  });
});

describe("an open approval dialog follows the current request", () => {
  const changed = "This request changed and can't be approved here any more.";

  it.each([
    [
      "the call exceeds the review limit",
      row(shown({ over_limit: true, fields: [] })),
      changed,
    ],
    [
      "the reviewed fields change",
      row(shown({ fields: [{ name: "count", value: "2" }] })),
      changed,
    ],
    [
      "the request was already decided",
      row(shown(), { status: "approved" }),
      "This request was approved.",
    ],
  ])(
    "disables Approve in the open dialog when %s",
    (_label, liveRow, message) => {
      const view = render(<ApprovalsTab gatewayId="gw" />);
      fireEvent.click(approveButton());
      const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
      const confirm = within(dialog).getByRole("button", {
        name: "Approve tool call",
      });
      expect(confirm).toBeEnabled();

      state.rows = [liveRow];
      view.rerender(<ApprovalsTab gatewayId="gw" />);

      expect(confirm).toBeDisabled();
      expect(within(dialog).getByText(message)).toBeVisible();
      expect(
        within(dialog).getByRole("button", { name: "Cancel" }),
      ).toBeEnabled();
    },
  );
});

describe("an approve is sent with the shown call's fingerprint only", () => {
  it("sends the call's fingerprint", async () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(approveButton());
    fireEvent.click(screen.getByRole("button", { name: "Approve tool call" }));
    await vi.waitFor(() =>
      expect(state.mutateAsync).toHaveBeenCalledExactlyOnceWith({
        approvalId: "test-approval-31",
        decision: "approve",
        argsHash: HASH,
      }),
    );
  });

  it("never approves with the request's own fingerprint when the call has none", async () => {
    state.rows = [row(shown({ args_hash: undefined }))];
    render(<ApprovalsTab gatewayId="gw" />);
    const approve = approveButton();
    if (approve) {
      fireEvent.click(approve);
      const confirm = screen.queryByRole("button", {
        name: "Approve tool call",
      });
      if (confirm) fireEvent.click(confirm);
    }
    await act(async () => {});
    expect(state.mutateAsync).not.toHaveBeenCalled();
  });

  it.each([
    ["the server now says it cannot be approved", shown({ approvable: false })],
    [
      "the call is now over the size limit",
      shown({ over_limit: true, fields: [] }),
    ],
    [
      "the call is no longer matched",
      { recorded: false, reason: "not_matched" },
    ],
  ])(
    "does not send an approve when, with the confirm open, %s",
    async (_label, call) => {
      let refresh;
      const Refreshable = () => {
        const [, update] = React.useReducer((n) => n + 1, 0);
        refresh = update;
        return <ApprovalsTab gatewayId="gw" />;
      };
      render(<Refreshable />);
      fireEvent.click(approveButton());
      const confirm = screen.getByRole("button", { name: "Approve tool call" });
      state.rows = [row(call)];
      act(() => refresh());
      fireEvent.click(confirm);
      await act(async () => {});
      expect(state.mutateAsync).not.toHaveBeenCalled();
    },
  );

  it("still sends a deny for a request whose arguments are not shown", async () => {
    state.rows = [row({ recorded: false, reason: "not_recorded" })];
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Deny" }));
    fireEvent.click(screen.getByRole("button", { name: "Deny request" }));
    await vi.waitFor(() =>
      expect(state.mutateAsync).toHaveBeenCalledExactlyOnceWith({
        approvalId: "test-approval-31",
        decision: "deny",
      }),
    );
  });
});
