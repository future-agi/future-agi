import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// The card's words: a plain title, one claim (these are the arguments that
// will be sent) and no promise of safety. A call over the size
// limit says it is too large to review and approve here, and links its full
// arguments in Tool calls only while the explorer is on. Synthetic values only.
const state = vi.hoisted(() => ({ status: {}, rows: null }));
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
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const HASH = "d".repeat(64);
const TOOL = "mailgun/send_message";
const TITLE = "Review the arguments before sending";
const SENT = "These are the arguments that will be sent.";
const TOO_LARGE =
  "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.";
const LINK = "See the full arguments in Tool calls";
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
const row = (call) => ({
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
});
const tooLarge = () =>
  row(shown({ over_limit: true, fields: [], size: 20000 }));
const features = (extra) => ({
  data: { features: { approvals: true, ...extra } },
});
const card = () =>
  screen.getByRole("article", { name: `Approval for ${TOOL}` });

beforeEach(() => {
  state.status = features({ tool_call_explorer: true });
  state.rows = [row(shown())];
});

describe("the approval card says plainly what it shows", () => {
  it("titles the arguments and claims only that they are what will be sent", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const el = card();
    expect(el).toHaveTextContent(TITLE);
    expect(el).toHaveTextContent(SENT);
    fireEvent.click(within(el).getByRole("button", { name: "Approve" }));
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    expect(dialog).toHaveTextContent(TITLE);
    expect(dialog).toHaveTextContent(SENT);
    for (const scope of [el, dialog])
      expect(scope.textContent).not.toMatch(
        /safe|verified|checked|summary|cut short|and \d+ more/i,
      );
  });

  it("says a call over the size limit is too large to review here, offers Deny only and links the full arguments with the explorer on", () => {
    state.rows = [tooLarge()];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
      null,
    );
    expect(within(card()).getByRole("button", { name: "Deny" })).toBeEnabled();
    expect(card()).toHaveTextContent(TOO_LARGE);
    expect(card()).not.toHaveTextContent(SENT);
    const link = within(card()).getByRole("link", { name: LINK });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=31$/);
  });

  it("says a call over the size limit is too large to review here and offers Deny only, with no link, with the explorer off", () => {
    state.status = features({});
    state.rows = [tooLarge()];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
      null,
    );
    expect(within(card()).getByRole("button", { name: "Deny" })).toBeEnabled();
    expect(card()).toHaveTextContent(TOO_LARGE);
    expect(within(card()).queryByRole("link")).toBeNull();
  });

  it("says the same in the deny dialog of a call over the size limit, with no approve there", () => {
    state.rows = [tooLarge()];
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Deny" }));
    const dialog = screen.getByRole("dialog", { name: "Deny tool call?" });
    expect(dialog).toHaveTextContent(TOO_LARGE);
    expect(within(dialog).queryByRole("button", { name: /approve/i })).toBe(
      null,
    );
  });
});
