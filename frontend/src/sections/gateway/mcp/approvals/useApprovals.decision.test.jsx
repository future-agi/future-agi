import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useApprovalDecision } from "./useApprovals";

// The decision hook posts an approve only with a full argument fingerprint:
// without one there is nothing shown to bind, so it sends nothing. A deny
// needs none. Loopback mock only.
const http = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: http.post },
  endpoints: {
    gateway: {
      mcpApprovals: "/agentcc/mcp/approvals/",
      mcpApproval: (id) => `/agentcc/mcp/approvals/${id}/`,
      mcpApprovalDecision: (id) => `/agentcc/mcp/approvals/${id}/decision/`,
    },
  },
}));

const HASH = "a".repeat(64);
const decision = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useApprovalDecision("gw"), { wrapper }).result
    .current;
};

beforeEach(() => {
  http.post.mockReset().mockResolvedValue({ data: { result: {} } });
});

describe("approval decision request", () => {
  it("posts an approve with the shown fingerprint", async () => {
    await decision().mutateAsync({
      approvalId: "test-approval-1",
      decision: "approve",
      argsHash: HASH,
    });
    expect(http.post).toHaveBeenCalledExactlyOnceWith(
      "/agentcc/mcp/approvals/test-approval-1/decision/",
      { decision: "approve", args_hash: HASH },
    );
  });

  it.each([
    ["no fingerprint", undefined],
    ["an empty fingerprint", ""],
    ["a short fingerprint", "a".repeat(63)],
    ["a fingerprint that is not hex", "z".repeat(64)],
  ])("sends no approve with %s", async (_label, argsHash) => {
    await expect(
      decision().mutateAsync({
        approvalId: "test-approval-1",
        decision: "approve",
        argsHash,
      }),
    ).rejects.toThrow();
    expect(http.post).not.toHaveBeenCalled();
  });

  it("posts a deny with no fingerprint", async () => {
    await decision().mutateAsync({
      approvalId: "test-approval-1",
      decision: "deny",
    });
    expect(http.post).toHaveBeenCalledExactlyOnceWith(
      "/agentcc/mcp/approvals/test-approval-1/decision/",
      { decision: "deny" },
    );
  });
});
