import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({
  rows: [],
  keys: [],
  vs: {},
  getKeys: vi.fn(),
  decide: vi.fn(),
  hasPollError: false,
  refetch: vi.fn(),
  notify: vi.fn(),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { features: { approvals: true, tool_call_explorer: true } },
  }),
}));
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: { mcp: { virtual_servers: state.vs } } }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: state.getKeys,
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: state.decide, isPending: false }),
  useApprovals: () => ({
    data: state.rows,
    isError: state.hasPollError,
    refetch: state.refetch,
  }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: state.notify }));

const HASH = "a".repeat(64);
const row = (extra) => ({
  approval_id: `ap-${extra.tool}`,
  org_id: "org",
  virtual_server_id: "support-vs",
  args_hash: HASH,
  agent_run_id: "run-1",
  principal: { kind: "key", key_id: "gk-1" },
  status: "pending",
  requested_at: "2026-11-24T03:47:00Z",
  expires_at: "2099-01-01T00:00:00Z",
  ...extra,
  call:
    extra.status === undefined || extra.status === "pending"
      ? {
          recorded: true,
          reason: "recorded",
          call_id: 31,
          kind: "fields",
          args_hash: HASH,
          over_limit: false,
          fields: [{ name: "query", value: '"synthetic"', type: "string" }],
        }
      : undefined,
});
const decision = {
  decided_by: "Alex Rivera",
  decided_at: "2026-11-24T04:10:00Z",
};

beforeEach(() => {
  state.keys = [];
  state.getKeys.mockReset().mockImplementation((_, { enabled }) => ({
    data: enabled ? state.keys : undefined,
  }));
  state.vs = {};
  state.decide.mockReset();
  state.hasPollError = false;
  state.refetch.mockReset();
  state.notify.mockReset();
  state.rows = [
    row({ tool: "acme__search" }),
    row({
      tool: "acme__create_ticket",
      principal: { kind: "user", user_id: "u1" },
      status: "approved",
      ...decision,
    }),
    row({
      tool: "acme__delete_ticket",
      principal: { kind: "oauth", client_id: "c1" },
      status: "denied",
      ...decision,
    }),
    row({ tool: "acme__read_ticket", status: "expired" }),
  ];
});

const card = (tool) =>
  screen.getByRole("article", { name: `Approval for ${tool}` });
const pendingCard = () => card("acme__search");
const approveButton = () =>
  within(pendingCard()).getByRole("button", { name: "Approve" });

const expectNoActions = (el) => {
  expect(
    within(el).queryByRole("button", { name: /^(Approve|Deny)$/ }),
  ).toBeNull();
  expect(
    within(el).getByRole("button", { name: "Copy reference" }),
  ).toBeEnabled();
};

describe("MCP approval cards", () => {
  it("keeps Approve and Deny on waiting requests only", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(approveButton()).toBeEnabled();
    expect(approveButton()).toHaveClass("MuiButton-outlined");
    const deny = within(pendingCard()).getByRole("button", { name: "Deny" });
    expect(deny).toBeEnabled();
    expect(deny).toHaveClass("MuiButton-outlined");
    expect(deny).not.toHaveClass("MuiButton-outlinedError");
    for (const tool of ["acme__create_ticket", "acme__delete_ticket"]) {
      expectNoActions(card(tool));
      expect(card(tool)).toHaveTextContent("Decided by Alex Rivera at");
    }
    expectNoActions(card("acme__read_ticket"));
    expect(card("acme__read_ticket")).not.toHaveTextContent("Decided by");
  });

  it.each(["5f0c6c1e-2b7a-4d1e-9a51-0e6a2d1c9b77", 735184])(
    "shows the decision time without displaying internal actor id %s",
    (id) => {
      state.rows[1].decided_by = id;
      render(<ApprovalsTab gatewayId="gw" />);
      const approved = card("acme__create_ticket");
      expect(approved).toHaveTextContent("Decision recorded at");
      expect(approved).not.toHaveTextContent(String(id));
    },
  );

  it("shows calendar dates for request, expiry, and decision times outside today", () => {
    const now = vi
      .spyOn(Date, "now")
      .mockReturnValue(new Date(2026, 10, 27, 12).getTime());
    const requested = new Date(2026, 10, 24, 3, 47).toISOString();
    const expires = new Date(2026, 10, 25, 11, 20).toISOString();
    const decided = new Date(2026, 10, 24, 4, 10).toISOString();
    Object.assign(state.rows[1], {
      requested_at: requested,
      expires_at: expires,
      decided_at: decided,
    });
    try {
      render(<ApprovalsTab gatewayId="gw" />);
      const approved = within(card("acme__create_ticket"));
      expect(approved.getByText("Nov 24, 03:47 AM")).toHaveAttribute(
        "dateTime",
        requested,
      );
      expect(approved.getByText("Nov 25, 11:20 AM")).toHaveAttribute(
        "dateTime",
        expires,
      );
      expect(approved.getByText("Nov 24, 04:10 AM")).toHaveAttribute(
        "dateTime",
        decided,
      );
    } finally {
      now.mockRestore();
    }
  });

  it("explains when requests will appear in the empty inbox", () => {
    state.rows = [];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.getByText("No approval requests")).toBeInTheDocument();
    expect(
      screen.getByText(/Requests appear here when an agent/),
    ).toBeInTheDocument();
    expect(screen.queryByRole("article")).toBeNull();
  });

  it("names the matching gateway API key without exposing its id", () => {
    state.keys = [
      { id: "gk-1", gatewayKeyId: "different-key", name: "Another key" },
      { gatewayKeyId: "gk-1", name: "Support bot" },
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(pendingCard()).toHaveTextContent(
      "Requested by Support bot (API key)",
    );
    expect(pendingCard()).not.toHaveTextContent(/gk-1|Another key/);
  });

  it.each([
    ["gk-1", false],
    ["Cached key name", true],
  ])(
    "falls back instead of showing an opaque or unreadable key name (%s)",
    (name, isError) => {
      state.getKeys.mockReturnValue({
        data: [{ gatewayKeyId: "gk-1", name }],
        isError,
      });
      render(<ApprovalsTab gatewayId="gw" />);
      expect(pendingCard()).toHaveTextContent("Requested by an API key");
      expect(pendingCard()).not.toHaveTextContent(name);
    },
  );

  it("uses plain language when only the caller kind is known", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(pendingCard()).toHaveTextContent("Requested by an API key");
    expect(card("acme__create_ticket")).toHaveTextContent(
      "Requested by a user",
    );
    expect(card("acme__delete_ticket")).toHaveTextContent(
      "Requested by an MCP client",
    );
  });

  it("identifies a runtime user without exposing the binding and distinguishes a missing requester", () => {
    state.rows[0].principal = { kind: "runtime", user_id: "internal-user-1" };
    state.rows.push(row({ tool: "acme__lookup", principal: undefined }));
    render(<ApprovalsTab gatewayId="gw" />);

    const missingRequester = card("acme__lookup");
    expect(missingRequester).toHaveTextContent("Requester not identified");
    expect(
      within(missingRequester).getByRole("button", { name: "Approve" }),
    ).toBeDisabled();

    expect(pendingCard()).toHaveTextContent(
      "Requested by a user via the agent runtime",
    );
    expect(pendingCard()).not.toHaveTextContent(
      /not identified|internal-user-1/,
    );
    expect(approveButton()).toBeEnabled();
  });

  it("names a runtime requester's matching API key", () => {
    state.rows = [
      row({
        tool: "acme__search",
        principal: { kind: "runtime", key_id: "gk-1" },
      }),
    ];
    state.keys = [{ gatewayKeyId: "gk-1", name: "Support bot" }];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(pendingCard()).toHaveTextContent(
      "Requested by Support bot (API key)",
    );
    expect(pendingCard()).not.toHaveTextContent(/not identified|gk-1/);
  });

  it("explains the binding for an actionable MCP client without an API key", () => {
    state.rows[0].principal = { kind: "oauth", client_id: "c1" };
    render(<ApprovalsTab gatewayId="gw" />);
    expect(pendingCard()).toHaveTextContent("Requested by an MCP client");
    expect(approveButton()).toBeEnabled();
    expect(screen.getByText(/Decisions apply only/)).toHaveTextContent(
      "the original tool, arguments, requester, and run",
    );
  });

  it("identifies the API key without rendering an unrecognized caller kind", () => {
    state.rows[0].principal = { kind: "zz", key_id: "gk-1" };
    render(<ApprovalsTab gatewayId="gw" />);
    expect(pendingCard()).toHaveTextContent("Requested by an API key");
    expect(pendingCard()).not.toHaveTextContent(/zz|gk-1/);
  });

  it("uses the same section heading style for both approval sections", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const [main, expired] = ["Tool approvals", "Expired requests"].map((name) =>
      getComputedStyle(screen.getByRole("heading", { name })),
    );
    expect(expired.fontSize).toBe(main.fontSize);
    expect(expired.fontWeight).toBe(main.fontWeight);
    expect(main.fontWeight).not.toBe("700");
  });

  it("looks up a virtual server title by slug or by id", () => {
    state.vs = { "support-vs": { id: "vs_01ABC", title: "Support agent" } };
    state.rows[1].virtual_server_id = "vs_01ABC";
    render(<ApprovalsTab gatewayId="gw" />);
    for (const tool of ["acme__search", "acme__create_ticket"])
      expect(card(tool)).toHaveTextContent("Virtual server: Support agent");
  });

  it("explains unresolved or unnamed virtual servers without exposing their ids", async () => {
    const explanation = "This server was removed or you can't see it.";
    const missingId = "00000000-0000-4000-8000-0000000000a9";
    state.vs = { "ops-vs": { id: "vs_02XYZ", title: " " } };
    state.rows[0].virtual_server_id = missingId;
    state.rows[1].virtual_server_id = "vs_02XYZ";
    render(<ApprovalsTab gatewayId="gw" />);
    // An id missing from the loaded config reads as a deleted server; a
    // configured server without a usable title reads as its name.
    expect(card("acme__create_ticket")).toHaveTextContent(
      "Virtual server: ops-vs",
    );
    expect(card("acme__create_ticket")).not.toHaveTextContent(/vs_02XYZ/);
    for (const [el, text] of [
      [pendingCard(), "Virtual server: Deleted virtual server"],
    ]) {
      const label = within(el).getByText(text);
      expect(label).toHaveAttribute("title", explanation);
      expect(el).not.toHaveTextContent(/support-vs|ops-vs|vs_02XYZ/);
      expect(el).not.toHaveTextContent(missingId);
    }
    const user = userEvent.setup();
    await user.tab(); // Refresh
    await user.tab();
    expect(
      within(pendingCard()).getByText("Virtual server: Deleted virtual server"),
    ).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(explanation);
    expect(screen.getByRole("tooltip")).not.toHaveTextContent(missingId);
  });

  it("copies the unresolved server id through Copy reference", async () => {
    const missingId = "00000000-0000-4000-8000-0000000000a9";
    state.rows[0].virtual_server_id = missingId;
    const user = userEvent.setup();
    render(<ApprovalsTab gatewayId="gw" />);
    expect(await navigator.clipboard.readText()).not.toContain(missingId);
    await user.click(
      within(pendingCard()).getByRole("button", { name: "Copy reference" }),
    );
    expect(await navigator.clipboard.readText()).toContain(
      `Virtual server: ${missingId}.`,
    );
  });

  it("lets status chips fit beside the tool or wrap without stretching", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    const approved = card("acme__create_ticket");
    const header = within(approved).getByText(
      "acme__create_ticket",
    ).parentElement;
    expect(header).toHaveTextContent("Approved");
    expect(header).toHaveStyle({ flexWrap: "wrap", alignItems: "center" });
  });

  it("explains why a confirmation closed when polling found a decision", async () => {
    const { rerender } = render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(approveButton());
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    state.rows[0].call = undefined;
    state.rows[0] = {
      ...state.rows[0],
      ...decision,
      status: "approved",
    };
    state.rows = [...state.rows];
    rerender(<ApprovalsTab gatewayId="gw" />);

    const notice = await screen.findByText(
      "This request was already approved.",
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(notice.closest('[role="status"]')).toHaveFocus();
    expect(pendingCard()).toHaveTextContent("Approved");
    expectNoActions(pendingCard());
    expect(state.decide).not.toHaveBeenCalled();
  });

  it("re-enables decisions without a stale refresh instruction when polling recovers", async () => {
    const { rerender } = render(<ApprovalsTab gatewayId="gw" />);
    const denyButton = () =>
      within(pendingCard()).getByRole("button", { name: "Deny" });
    fireEvent.click(approveButton());
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    state.hasPollError = true;
    rerender(<ApprovalsTab gatewayId="gw" />);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Decisions are disabled until Refresh succeeds.",
    );
    expect(approveButton()).toBeDisabled();
    expect(denyButton()).toBeDisabled();

    state.hasPollError = false;
    rerender(<ApprovalsTab gatewayId="gw" />);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(approveButton()).toBeEnabled();
    expect(denyButton()).toBeEnabled();
    const notice = screen.getByRole("status");
    expect(notice).toHaveTextContent("could not be checked");
    expect(notice).not.toHaveTextContent(/refresh/i);
    expect(state.refetch).not.toHaveBeenCalled();
    expect(state.decide).not.toHaveBeenCalled();
  });

  it.each([
    ["Approve", "Approve tool call"],
    ["Deny", "Deny request"],
  ])(
    "returns focus to the request when %s conflicts",
    async (action, confirm) => {
      state.decide.mockRejectedValue({ statusCode: 409 });
      const user = userEvent.setup();
      render(<ApprovalsTab gatewayId="gw" />);
      act(() =>
        within(pendingCard()).getByRole("button", { name: action }).focus(),
      );
      await user.keyboard("{Enter}");
      act(() => screen.getByRole("button", { name: confirm }).focus());
      await user.keyboard("{Enter}");

      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      expect(pendingCard()).toHaveFocus();
      const notice = within(pendingCard()).getByRole("alert");
      expect(notice).toHaveAttribute("aria-live", "polite");
      expect(notice).toHaveTextContent(
        "The decision could not be confirmed, so refresh before you try again.",
      );
      expect(pendingCard()).toHaveAccessibleDescription(notice.textContent);
      expect(approveButton()).toBeDisabled();
    },
  );

  it("lets a decision be retried after a timeout and ignores the older reply", async () => {
    vi.useFakeTimers();
    try {
      let replyToFirst;
      let replyToRetry;
      state.decide
        .mockReturnValueOnce(
          new Promise((resolve) => {
            replyToFirst = resolve;
          }),
        )
        .mockReturnValueOnce(
          new Promise((resolve) => {
            replyToRetry = resolve;
          }),
        );
      render(<ApprovalsTab gatewayId="gw" />);
      fireEvent.click(approveButton());
      fireEvent.click(
        screen.getByRole("button", { name: "Approve tool call" }),
      );

      expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
      await act(async () => vi.advanceTimersByTimeAsync(30000));
      expect(screen.getByText(/The gateway did not reply/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Close" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      expect(state.decide).toHaveBeenCalledTimes(2);

      await act(async () => replyToFirst({ status: "denied" }));
      expect(
        screen.getByRole("dialog", { name: "Approve tool call?" }),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Saving…" })).toBeDisabled();
      expect(state.notify).not.toHaveBeenCalled();

      await act(async () => replyToRetry({ status: "approved" }));
      expect(state.notify).toHaveBeenCalledExactlyOnceWith("Request approved", {
        variant: "success",
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("clears the decision warning only after a successful refresh", async () => {
    state.decide.mockRejectedValue({ statusCode: 409 });
    state.refetch
      .mockResolvedValueOnce({ isSuccess: false })
      .mockResolvedValueOnce({ isSuccess: true });
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(approveButton());
    fireEvent.click(screen.getByRole("button", { name: "Approve tool call" }));

    const warning = () =>
      screen.queryByText(
        "The decision could not be confirmed, so refresh before you try again.",
      );
    await waitFor(() => expect(warning()).toBeInTheDocument());
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const refresh = () => screen.getByRole("button", { name: "Refresh" });
    await act(async () => fireEvent.click(refresh()));
    expect(warning()).toBeInTheDocument();

    await act(async () => fireEvent.click(refresh()));
    expect(warning()).toBeNull();
    expect(approveButton()).toBeEnabled();
    expect(state.decide).toHaveBeenCalledTimes(1);
  });

  it("confirms once, announces success, and moves focus to the decided card", async () => {
    state.decide.mockImplementation(async () => {
      const decided = {
        ...state.rows[0],
        ...decision,
        status: "approved",
        call: undefined,
      };
      state.rows = [decided, ...state.rows.slice(1)];
      return decided;
    });
    render(<ApprovalsTab gatewayId="gw" />);
    act(() => approveButton().focus());
    fireEvent.click(approveButton());
    expect(state.decide).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Approve tool call" }));
    await waitFor(() => expect(pendingCard()).toHaveFocus());
    expect(state.decide).toHaveBeenCalledExactlyOnceWith({
      approvalId: "ap-acme__search",
      decision: "approve",
      argsHash: HASH,
    });
    expect(state.notify).toHaveBeenCalledExactlyOnceWith("Request approved", {
      variant: "success",
    });
    expect(pendingCard()).toHaveTextContent("Decided by Alex Rivera at");
    expectNoActions(pendingCard());
  });
});
