import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

// Synthetic values only (corp.example).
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

const SENT = "These are the arguments that will be sent.";
const BOUND = "The arguments this request is bound to.";
const HASH = "c".repeat(64);
const FIELDS = [
  { name: "body.to", value: '"a@corp.example"', type: "string" },
  { name: "body.memo", value: '"א 12 34 56"', type: "string" },
];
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
const row = (call, extra = {}) => ({
  approval_id: "test-approval-7",
  tool: "rest/create_item",
  agent_run_id: "test-run-7",
  virtual_server_id: "test-vs-7",
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  args_hash: HASH,
  principal: { kind: "key", key_id: "test-key-7" },
  call,
  ...extra,
});
const features = (extra) => ({
  data: { features: { approvals: true, ...extra } },
});
const card = () =>
  screen.getByRole("article", { name: "Approval for rest/create_item" });

beforeEach(() => {
  state.status = features({ tool_call_explorer: true });
  state.rows = [row(shownCall())];
  state.mutateAsync = vi.fn().mockResolvedValue({});
});

describe("only a request that can still be approved says what will be sent", () => {
  it("says will be sent on a pending card and in the Approve dialog", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(SENT);
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    expect(screen.getByRole("dialog")).toHaveTextContent(SENT);
  });

  it("uses the neutral line in the Deny dialog", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Deny" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(BOUND);
    expect(dialog).not.toHaveTextContent(SENT);
  });

  for (const extra of [
    { status: "denied", decided_at: "2026-01-01T00:01:00Z" },
    { status: "approved", decided_at: "2026-01-01T00:01:00Z" },
    { status: "used", decided_at: "2026-01-01T00:01:00Z" },
    { status: "expired" },
    { status: "pending", expires_at: "2020-01-01T00:00:00Z" },
  ])
    it(`uses a neutral heading on a ${extra.status} row expiring ${extra.expires_at || "later"}`, () => {
      state.rows = [row(shownCall(), extra)];
      render(<ApprovalsTab gatewayId="gw" />);
      expect(within(card()).getByText("Arguments")).toBeInTheDocument();
      expect(card()).not.toHaveTextContent(SENT);
    });
});

describe("paths and values show their code points in the order sent", () => {
  it("overrides bidi reordering left to right and keeps every space", () => {
    state.rows = [
      row(
        shownCall({
          fields: [{ name: '["א 1"]', value: "2", type: "number" }, ...FIELDS],
        }),
      ),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    for (const id of ["approval-argument-name", "approval-argument-value"]) {
      const els = within(card()).getAllByTestId(id);
      expect(els).toHaveLength(3);
      for (const el of els) {
        const style = window.getComputedStyle(el);
        expect(style.unicodeBidi).toBe("bidi-override");
        expect(style.direction).toBe("ltr");
        expect(style.whiteSpace).toBe("break-spaces");
        expect(style.fontFamily).toMatch(/monospace/);
        expect(style.overflow).not.toBe("hidden");
        expect(style.textOverflow).not.toBe("ellipsis");
      }
    }
    expect(card().textContent).toContain('"א 12 34 56"');
  });
});

describe("an approve the server refuses shows the server's reason", () => {
  const approve = () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(within(card()).getByRole("button", { name: "Approve" }));
    fireEvent.click(screen.getByRole("button", { name: "Approve tool call" }));
  };

  it("shows a 409 message as plain text instead of the generic line", async () => {
    const reason = "The arguments changed since this card was shown <b>x</b>.";
    state.mutateAsync = vi
      .fn()
      .mockRejectedValue({ statusCode: 409, message: reason });
    approve();
    const alert = await screen.findByText(reason);
    expect(alert.querySelector("b")).toBe(null);
    expect(screen.queryByText(/could not be confirmed/)).toBe(null);
  });

  it("keeps the generic line for other failures", async () => {
    state.mutateAsync = vi
      .fn()
      .mockRejectedValue({ statusCode: 500, message: "synthetic-sentinel" });
    approve();
    expect(
      await screen.findByText(/decision could not be confirmed/),
    ).toBeTruthy();
    expect(screen.queryByText(/synthetic-sentinel/)).toBe(null);
  });
});

describe("arguments too large to store offer Deny only", () => {
  const TEXT =
    "The arguments exceed the review size limit, so this request can't be approved here. Deny it, then ask the agent to make a new request with smaller arguments.";
  const tooLargeCall = () => {
    const call = shownCall({
      reason: "too_large",
      over_limit: true,
      fields: [],
    });
    delete call.call_id;
    return call;
  };

  it("says so with Deny only and no link when no call id is sent", () => {
    state.rows = [row(tooLargeCall())];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(TEXT);
    expect(card()).not.toHaveTextContent(SENT);
    expect(card()).not.toHaveTextContent("{}");
    expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
      null,
    );
    expect(within(card()).getByRole("button", { name: "Deny" })).toBeEnabled();
    expect(within(card()).queryByRole("link")).toBe(null);
  });

  it("links the full arguments only with a call id and the explorer on", () => {
    state.rows = [row({ ...tooLargeCall(), call_id: 41 })];
    const { unmount } = render(<ApprovalsTab gatewayId="gw" />);
    const link = within(card()).getByRole("link", {
      name: "See the full arguments in Tool calls",
    });
    expect(link.getAttribute("href")).toMatch(/\?hub=calls&sub=log&call=41$/);
    unmount();
    state.status = features({});
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(TEXT);
    expect(within(card()).queryByRole("link")).toBe(null);
  });
});

describe("a recorded call without a list of fields is not approvable", () => {
  for (const [label, fields] of [
    ["missing", undefined],
    ["an object", {}],
    ["a string", "[]"],
  ])
    it(`says its arguments are not shown when fields is ${label}`, () => {
      const call = shownCall({ fields });
      if (fields === undefined) delete call.fields;
      state.rows = [row(call)];
      render(<ApprovalsTab gatewayId="gw" />);
      expect(card()).toHaveTextContent(/not shown/);
      expect(card()).not.toHaveTextContent("{}");
      expect(card()).not.toHaveTextContent(SENT);
      expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
        null,
      );
    });

  it("says the same for an older summary shape with no fields", () => {
    const call = shownCall({ kind: "email", recipients: ["a@corp.example"] });
    delete call.fields;
    state.rows = [row(call)];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(card()).toHaveTextContent(/not shown/);
    expect(within(card()).queryByRole("button", { name: "Approve" })).toBe(
      null,
    );
  });
});
