import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: "" }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({
    isError: false,
    refetch: vi.fn(),
    data: [
      {
        approval_id: "test-approval",
        args_hash: "a".repeat(64),
        principal: { kind: "key", key_id: "person-key" },
        tool: "mock/delete_file",
        agent_run_id: "run-person",
        virtual_server_id: "review",
        status: "pending",
        requested_at: new Date(2026, 10, 22, 6, 41, 0).toISOString(),
        expires_at: new Date(2026, 10, 25, 10, 0, 0).toISOString(),
        decided_at: new Date(2026, 10, 20, 10, 0, 0).toISOString(),
        decided_by: "Ada",
      },
    ],
  }),
}));

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 10, 22, 9, 0, 0));
});
afterEach(() => vi.useRealTimers());

describe("ApprovalsTab dates (G2)", () => {
  it("renders requested, expires and decided as <time> in the ruled format", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    for (const text of ["06:41 AM", "Nov 25, 10:00 AM", "Nov 20, 10:00 AM"]) {
      const time = screen.getByText(text);
      expect(time.tagName, text).toBe("TIME");
      expect(time, text).toHaveAttribute("title");
    }
  });
});
