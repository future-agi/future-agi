import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import { useApprovalDecision } from "../approvals/useApprovals";
import {
  isPendingApproval,
  pendingApprovalCount,
  usePendingApprovalCount,
} from "./usePendingApprovalCount";

// The Approvals tab's pending count reads the tab's own approvals query, so
// a decision made on the tab refreshes the count too.
const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: api.get, post: api.post },
  endpoints: {
    gateway: {
      mcpApprovals: "/agentcc/mcp/approvals/",
      mcpApproval: (id) => `/agentcc/mcp/approvals/${id}/`,
      mcpApprovalDecision: (id) => `/agentcc/mcp/approvals/${id}/decision/`,
    },
  },
}));

const FUTURE = "2099-01-01T00:00:00Z";
const PAST = "2001-01-01T00:00:00Z";
// An approve binds the fingerprint of the arguments shown.
const ARGS_HASH = "a".repeat(64);
const approval = (id, status, expires_at = FUTURE) => ({
  approval_id: id,
  status,
  expires_at,
});

describe("pendingApprovalCount", () => {
  it("counts the requests an admin can still decide", () => {
    expect(
      pendingApprovalCount([
        approval("a", "pending"),
        approval("b", "pending"),
        approval("c", "approved"),
        approval("d", "denied"),
        approval("e", "pending", PAST),
        approval("f", "expired"),
      ]),
    ).toBe(2);
  });

  it("is zero for no list", () => {
    expect(pendingApprovalCount(undefined)).toBe(0);
    expect(pendingApprovalCount({})).toBe(0);
  });

  it("does not count a pending request whose expiry has passed", () => {
    expect(isPendingApproval(approval("a", "pending", PAST))).toBe(false);
    expect(isPendingApproval(approval("a", "pending", "not a date"))).toBe(
      false,
    );
  });
});

function Probe({ enabled = true }) {
  const count = usePendingApprovalCount("gw-1", enabled);
  const decision = useApprovalDecision("gw-1");
  return (
    <>
      <span data-testid="count">{count}</span>
      <button
        type="button"
        onClick={() =>
          decision.mutate({
            approvalId: "a",
            decision: "approve",
            argsHash: ARGS_HASH,
          })
        }
      >
        Approve a
      </button>
    </>
  );
}

Probe.propTypes = { enabled: PropTypes.bool };

describe("usePendingApprovalCount", () => {
  beforeEach(() => {
    api.get.mockReset();
    api.post.mockReset();
  });

  it("reads the approvals list and drops after a decision", async () => {
    api.get.mockResolvedValue({
      data: {
        result: [approval("a", "pending"), approval("b", "pending")],
      },
    });
    renderMcp(<Probe />);
    await waitFor(() =>
      expect(screen.getByTestId("count").textContent).toBe("2"),
    );
    expect(api.get).toHaveBeenCalledWith("/agentcc/mcp/approvals/");

    api.post.mockResolvedValue({ data: { result: {} } });
    api.get.mockResolvedValue({
      data: {
        result: [approval("a", "approved"), approval("b", "pending")],
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Approve a" }));
    await waitFor(() =>
      expect(screen.getByTestId("count").textContent).toBe("1"),
    );
    expect(api.post).toHaveBeenCalledWith(
      "/agentcc/mcp/approvals/a/decision/",
      { decision: "approve", args_hash: ARGS_HASH },
    );
  });

  it("reads nothing while approvals are off", async () => {
    renderMcp(<Probe enabled={false} />);
    expect(screen.getByTestId("count").textContent).toBe("0");
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(api.get).not.toHaveBeenCalled();
  });

  it("is zero when the list cannot be read", async () => {
    api.get.mockRejectedValue(new Error("boom"));
    renderMcp(<Probe />);
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(screen.getByTestId("count").textContent).toBe("0");
  });
});
