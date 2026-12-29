import React, { useState } from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { act, fireEvent, screen, within } from "@testing-library/react";
import { onlineManager } from "@tanstack/react-query";
import { renderMcp } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: http.get, post: http.post },
  endpoints: {
    gateway: {
      mcpApprovals: "/agentcc/mcp/approvals/",
      mcpApproval: (id) => `/agentcc/mcp/approvals/${id}/`,
      mcpApprovalDecision: (id) => `/agentcc/mcp/approvals/${id}/decision/`,
    },
  },
}));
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
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const HASH = "a".repeat(64);
const pending = {
  approval_id: "test-request",
  tool: "demo__lookup",
  principal: { kind: "user", user_id: "synthetic-user" },
  args_hash: HASH,
  call: {
    recorded: true,
    reason: "recorded",
    call_id: 31,
    kind: "fields",
    args_hash: HASH,
    over_limit: false,
    fields: [{ name: "query", value: '"synthetic"', type: "string" }],
  },
  status: "pending",
  requested_at: "2026-01-01T00:00:00Z",
  expires_at: "2099-01-01T00:00:00Z",
};
const withStatus = (row, status, extra = {}) => ({
  ...row,
  ...extra,
  status,
  ...(status === "pending" ? {} : { call: undefined }),
});
const list = (row) => ({ data: { result: [row] } });
const card = () =>
  within(screen.getByRole("article", { name: "Approval for demo__lookup" }));
const choose = (action, confirm) => {
  fireEvent.click(card().getByRole("button", { name: action }));
  fireEvent.click(screen.getByRole("button", { name: confirm }));
};
const advance = (ms) => act(async () => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  http.get.mockReset();
  http.post.mockReset();
});

it.each([
  ["Approve", "Approve tool call", "Approved"],
  ["Deny", "Deny request", "Denied"],
])(
  "shows %s acknowledged while the list read is held past the reply deadline",
  async (action, confirm, label) => {
    vi.useFakeTimers();
    try {
      let finishRead;
      const slowRead = new Promise((resolve) => {
        finishRead = resolve;
      });
      http.get.mockResolvedValueOnce(list(pending)).mockReturnValue(slowRead);
      http.post.mockResolvedValue({
        data: {
          result: withStatus(
            pending,
            label.toLowerCase(),
            label === "Approved" ? { note: label } : {},
          ),
        },
      });
      renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
      await advance(10);
      choose(action, confirm);
      await advance(10);
      await advance(31000);

      // If the false timeout offers another submission, exercise it.
      const retry = screen.queryByRole("button", { name: "Try again" });
      const noReply = screen.queryByText(/The gateway did not reply/);
      if (retry) {
        fireEvent.click(retry);
        await advance(10);
      }
      expect(http.get.mock.calls.length).toBeGreaterThan(1);
      expect(http.post).toHaveBeenCalledTimes(1);
      expect(noReply).toBeNull();
      expect(retry).toBeNull();
      expect(card().getByText(label)).toBeInTheDocument();
      expect(
        card().queryByRole("button", { name: /^(approve|deny)$/i }),
      ).toBeNull();

      // A stale list response must not restore a way to submit this decision.
      finishRead(list(pending));
      await advance(10);
      expect(card().getByText(label)).toBeInTheDocument();
      expect(
        card().queryByRole("button", { name: /^(approve|deny)$/i }),
      ).toBeNull();
      expect(http.post).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  },
);

// Switching console tabs unmounts approvals but preserves the query client.
function ApprovalTabs() {
  const [showApprovals, setShowApprovals] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setShowApprovals(!showApprovals)}>
        {showApprovals ? "Tool calls" : "Approvals"}
      </button>
      {showApprovals && <ApprovalsTab gatewayId="synthetic-gateway" />}
    </>
  );
}

it("keeps an acknowledged approval when returning to the tab while its refresh is paused", async () => {
  vi.useFakeTimers();
  try {
    let disconnectRead;
    let finishRead;
    http.get
      .mockResolvedValueOnce(list(pending))
      .mockReturnValueOnce(
        new Promise((_, reject) => {
          disconnectRead = reject;
        }),
      )
      .mockReturnValue(
        new Promise((resolve) => {
          finishRead = resolve;
        }),
      );
    let acknowledge;
    http.post
      .mockReturnValueOnce(
        new Promise((resolve) => {
          acknowledge = resolve;
        }),
      )
      .mockRejectedValue({ statusCode: 409 });
    const { client } = renderMcp(<ApprovalTabs />);
    client.setDefaultOptions({ queries: { gcTime: 60_000, retry: 1 } });
    fireEvent.click(screen.getByRole("button", { name: "Approvals" }));
    await advance(20);
    choose("Approve", "Approve tool call");
    await advance(20);
    expect(http.post).toHaveBeenCalledTimes(1);
    await act(async () =>
      acknowledge({
        data: { result: withStatus(pending, "approved", { note: "Approved" }) },
      }),
    );
    await advance(500);
    expect(http.get).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(card().getByText("Approved")).toBeInTheDocument();

    await act(async () => {
      onlineManager.setOnline(false);
      disconnectRead(new Error("Network disconnected"));
    });
    await advance(1500);
    expect(
      client.getQueryState(["mcp-approvals", "synthetic-gateway"])?.fetchStatus,
    ).toBe("paused");
    fireEvent.click(screen.getByRole("button", { name: "Tool calls" }));
    await advance(61_000);
    fireEvent.click(screen.getByRole("button", { name: "Approvals" }));
    await advance(20);

    await act(async () => onlineManager.setOnline(true));
    await advance(20);
    expect(http.get).toHaveBeenCalledTimes(3);
    if (card().queryByRole("button", { name: "Approve" })) {
      choose("Approve", "Approve tool call");
      await advance(20);
    }
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(card().getByText("Approved")).toBeInTheDocument();

    await act(async () => finishRead(list(pending)));
    await advance(20);
    expect(card().getByText("Approved")).toBeInTheDocument();
    expect(
      card().queryByRole("button", { name: /^(approve|deny)$/i }),
    ).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Tool calls" }));
    await advance(61_000);
    expect(
      client.getQueryState(["mcp-approvals", "synthetic-gateway"]),
    ).toBeUndefined();
    expect(
      client.getQueryState(["mcp-approval-decisions", "synthetic-gateway"]),
    ).toBeUndefined();
  } finally {
    onlineManager.setOnline(true);
    vi.useRealTimers();
  }
});

it.each([true, false])(
  "keeps a late acknowledgement when the retry conflict arrives first: %s",
  async (conflictFirst) => {
    vi.useFakeTimers();
    try {
      let acknowledge;
      let conflict;
      http.get.mockResolvedValue(list(pending));
      http.post
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              acknowledge = resolve;
            }),
        )
        .mockImplementationOnce(
          () =>
            new Promise((_, reject) => {
              conflict = reject;
            }),
        );
      renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
      await advance(10);
      choose("Approve", "Approve tool call");
      await advance(31000);
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      await advance(10);
      expect(http.post).toHaveBeenCalledTimes(2);

      const refuseRetry = async () => {
        await act(async () => conflict({ statusCode: 409 }));
        await advance(10);
      };
      if (conflictFirst) await refuseRetry();
      await act(async () =>
        acknowledge({
          data: {
            result: withStatus(pending, "approved", { note: "Approved" }),
          },
        }),
      );
      await advance(10);
      await advance(500);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(card().getByText("Approved")).toBeInTheDocument();
      if (!conflictFirst) await refuseRetry();
      expect(card().queryByRole("alert")).toBeNull();
      expect(card().queryByRole("button", { name: "Approve" })).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  },
);

it("does not close a different request when an earlier decision arrives", async () => {
  vi.useFakeTimers();
  try {
    const other = {
      ...pending,
      approval_id: "other-request",
      tool: "demo__review",
    };
    let acknowledge;
    http.get.mockResolvedValue({ data: { result: [pending, other] } });
    http.post.mockImplementation(
      () =>
        new Promise((resolve) => {
          acknowledge = resolve;
        }),
    );
    renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
    await advance(10);
    choose("Approve", "Approve tool call");
    await advance(31000);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await advance(500);
    const otherCard = screen.getByRole("article", {
      name: "Approval for demo__review",
    });
    fireEvent.click(within(otherCard).getByRole("button", { name: "Deny" }));

    await act(async () => acknowledge(list(withStatus(pending, "approved"))));
    await advance(500);
    expect(
      screen.getByRole("dialog", { name: "Deny tool call?" }),
    ).toHaveTextContent("demo__review");
    expect(http.post).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});

const notPending = {
  statusCode: 409,
  message: "This approval is no longer pending. Refresh the list.",
};

it.each([
  ["the deadline passes while deciding", 1000, "pending", 1100],
  ["the refreshed list reports expiry", 60000, "expired", 1100],
  ["the refusal arrives after the reply deadline", 1000, "pending", 31000],
])(
  "explains how to request a new approval when %s",
  async (_scenario, expiresIn, readStatus, replyAfter) => {
    vi.useFakeTimers();
    try {
      const expiring = {
        ...pending,
        expires_at: new Date(Date.now() + expiresIn).toISOString(),
      };
      let refuse;
      http.get
        .mockResolvedValueOnce(list(expiring))
        .mockResolvedValue(list({ ...expiring, status: readStatus }));
      http.post.mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            refuse = reject;
          }),
      );
      renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
      await advance(10);
      choose("Approve", "Approve tool call");
      await advance(replyAfter);
      await act(async () => refuse(notPending));
      await advance(10);
      await advance(500);

      expect(screen.queryByRole("dialog")).toBeNull();
      expect(screen.queryByText(/someone already decided/i)).toBeNull();
      expect(
        screen.getByText(/request expired\. Ask the agent.*new request/i),
      ).toBeInTheDocument();
      expect(card().getByText("Expired")).toBeInTheDocument();
      expect(http.post).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  },
);

it("keeps the competing decision explanation when the list reports expiry but records an earlier decision", async () => {
  vi.useFakeTimers();
  try {
    const expiresAt = Date.now() + 1000;
    const expiring = {
      ...pending,
      expires_at: new Date(expiresAt).toISOString(),
    };
    let finishRead;
    let refuse;
    http.get.mockResolvedValueOnce(list(expiring)).mockReturnValue(
      new Promise((resolve) => {
        finishRead = resolve;
      }),
    );
    http.post.mockReturnValueOnce(
      new Promise((_, reject) => {
        refuse = reject;
      }),
    );
    renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
    await advance(10);
    choose("Approve", "Approve tool call");
    await advance(650);
    await act(async () => refuse(notPending));
    await advance(610);
    expect(http.get).toHaveBeenCalledTimes(2);

    // The list endpoint may project a decided record as expired after the deadline.
    await act(async () =>
      finishRead(
        list({
          ...expiring,
          status: "expired",
          decided_at: new Date(expiresAt - 500).toISOString(),
          decided_by: "Synthetic reviewer",
        }),
      ),
    );
    await advance(10);
    expect(card().getByText("Expired")).toBeInTheDocument();
    expect(card().getByRole("alert")).toHaveTextContent(
      /someone already decided/i,
    );
    expect(http.post).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});

it("keeps an ambiguous refusal neutral until the list confirms expiry", async () => {
  vi.useFakeTimers();
  try {
    // The server's deadline has passed but the browser clock still shows time left.
    const expiring = {
      ...pending,
      expires_at: new Date(Date.now() + 20_000).toISOString(),
    };
    let finishRead;
    http.get.mockResolvedValueOnce(list(expiring)).mockReturnValue(
      new Promise((resolve) => {
        finishRead = resolve;
      }),
    );
    http.post.mockRejectedValueOnce(notPending);
    renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
    await advance(10);
    choose("Approve", "Approve tool call");
    await advance(10);
    await advance(500);
    expect(http.get).toHaveBeenCalledTimes(2);
    const unresolvedCopy = card().getByRole("alert").textContent;

    await act(async () => finishRead(list({ ...expiring, status: "expired" })));
    await advance(10);
    expect(card().getByRole("alert")).toHaveTextContent(
      /request expired.*new request/i,
    );
    // A 409 with a message is the server's refusal, shown as its own text.
    expect(unresolvedCopy).toBe(notPending.message);
  } finally {
    vi.useRealTimers();
  }
});

it("keeps the decision conflict explanation when the list confirms another decision", async () => {
  vi.useFakeTimers();
  try {
    const expiring = {
      ...pending,
      expires_at: new Date(Date.now() + 1000).toISOString(),
    };
    let refuse;
    http.get
      .mockResolvedValueOnce(list(expiring))
      .mockResolvedValue(list({ ...expiring, status: "denied" }));
    http.post.mockImplementationOnce(
      () =>
        new Promise((_, reject) => {
          refuse = reject;
        }),
    );
    renderMcp(<ApprovalsTab gatewayId="synthetic-gateway" />);
    await advance(10);
    choose("Approve", "Approve tool call");
    await advance(1100);
    await act(async () => refuse(notPending));
    await advance(10);
    await advance(500);

    expect(card().getByText("Denied")).toBeInTheDocument();
    expect(card().getByRole("alert")).toHaveTextContent(
      "Someone already decided this request. Refresh to see the latest.",
    );
    expect(http.post).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});
