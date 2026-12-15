import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
const gatewayConfig = {
  data: {
    mcp: {
      virtual_servers: {
        review: { id: "vs_test_review", title: "Code review" },
        untitled: { id: "vs_test_untitled" },
        // This ID intentionally collides with the `review` config key. The
        // exact key must win over a stored-ID match from another server.
        other: { id: "review", title: "Other server" },
      },
    },
  },
};
vi.mock("../../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => gatewayConfig,
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true, disabledReason: "" }),
}));
vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: () => ({ data: [] }),
}));
const row = (extra) => ({
  approval_id: "ap-1",
  args_hash: "a".repeat(64),
  principal: { kind: "key", key_id: "person-key" },
  tool: "mock/delete_file",
  agent_run_id: "run-person-xyz",
  virtual_server_id: "vs_test_review",
  status: "pending",
  requested_at: new Date(2026, 10, 22, 6, 41, 0).toISOString(),
  expires_at: new Date(2099, 10, 25, 10, 0, 0).toISOString(),
  ...extra,
});
const rows = { list: [] };
beforeEach(() => {
  rows.list = [row()];
  gatewayConfig.data = {
    mcp: {
      virtual_servers: {
        review: { id: "vs_test_review", title: "Code review" },
        untitled: { id: "vs_test_untitled" },
        other: { id: "review", title: "Other server" },
      },
    },
  };
});
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({
    isError: false,
    refetch: vi.fn(),
    data: rows.list,
  }),
}));

describe("ApprovalsTab (G24c words, A6)", () => {
  it("shows the virtual server's name, never a run or server id", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.getByText("Virtual server: Code review")).toBeInTheDocument();
    expect(screen.queryByText(/Other server/)).toBeNull();
    expect(screen.queryByText(/run-person-xyz/)).toBeNull();
    expect(screen.queryByText(/No run id/)).toBeNull();
    expect(screen.queryByText(/vs_test_review/)).toBeNull();
  });
  it("prefers an exact config key over another server's matching stored id", () => {
    rows.list = [row({ virtual_server_id: "review" })];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.getByText("Virtual server: Code review")).toBeInTheDocument();
    expect(screen.queryByText(/Other server/)).toBeNull();
  });
  it("names it as the Tool calls tab does: its slug without a title, deleted when gone", () => {
    rows.list = [
      row({ approval_id: "ap-2", virtual_server_id: "vs_test_untitled" }),
      row({
        approval_id: "ap-3",
        virtual_server_id: "gone-1",
        agent_run_id: "",
      }),
    ];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.getByText("Virtual server: untitled")).toBeInTheDocument();
    expect(
      screen.getByText("Virtual server: Deleted virtual server"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/gone-1/)).toBeNull();
    expect(screen.queryByText(/vs_test_untitled/)).toBeNull();
  });
  it("explains an unknown server without exposing its id", () => {
    gatewayConfig.data = undefined;
    rows.list = [row({ virtual_server_id: "gone-1", agent_run_id: "" })];
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.getByText("Unknown server")).toHaveAttribute(
      "title",
      "This server was removed or you can't see it.",
    );
    expect(screen.queryByText(/gone-1/)).toBeNull();
  });
  it("copies the run and server ids behind Copy reference", () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.assign(navigator, { clipboard: { writeText } });
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getByRole("button", { name: "Copy reference" }));
    const copied = writeText.mock.calls[0][0];
    expect(copied).toContain("run-person-xyz");
    expect(copied).toContain("vs_test_review");
  });
});
