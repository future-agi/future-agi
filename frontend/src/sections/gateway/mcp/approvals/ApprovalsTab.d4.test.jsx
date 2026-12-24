import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { renderMcp as render } from "../testing/renderMcp";
import ApprovalsTab from "./ApprovalsTab";

const state = vi.hoisted(() => ({ rows: [] }));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({ data: { features: { approvals: true } } }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("./useApprovals", () => ({
  approvalRoutesReady: () => true,
  useApprovalDecision: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useApprovals: () => ({ data: state.rows }),
}));

const FINGERPRINT = "a".repeat(64);
beforeEach(() => {
  state.rows = [
    {
      approval_id: "review-a",
      tool: "mock/delete_file",
      agent_run_id: "run-a",
      virtual_server_id: "review",
      status: "pending",
      requested_at: "2026-01-01T00:00:00Z",
      expires_at: "2099-01-01T00:00:00Z",
      args_hash: FINGERPRINT,
      // The arguments shown in full, so Approve is offered.
      call: {
        recorded: true,
        reason: "recorded",
        kind: "fields",
        args_hash: FINGERPRINT,
        over_limit: false,
        fields: [{ name: "path", value: '"/tmp/example.txt"', type: "string" }],
      },
      principal: {
        kind: "key",
        key_id: "key-a",
        user_id: "user-a",
        client_id: "client-a",
      },
    },
    {
      approval_id: "review-b",
      tool: "mock/read_file",
      agent_run_id: "run-b",
      virtual_server_id: "review",
      status: "pending",
      requested_at: "2026-01-01T00:00:00Z",
      expires_at: "2020-01-01T00:00:00Z",
      args_hash: "b".repeat(64),
      principal: { kind: "key", key_id: "key-b" },
    },
  ];
});

describe("Approvals (D4, no raw ids)", () => {
  it("keeps the fingerprint and ids out of the card, behind Copy reference", () => {
    const writeText = vi.fn().mockResolvedValue();
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    render(<ApprovalsTab gatewayId="gw" />);
    const card = screen.getAllByRole("article")[0];
    for (const text of [FINGERPRINT, "key-a", "user-a", "client-a"])
      expect(card.textContent).not.toContain(text);
    expect(card.textContent).not.toMatch(/Key ID|User ID|Client ID/);
    fireEvent.click(
      within(card).getByRole("button", { name: "Copy reference" }),
    );
    const copied = writeText.mock.calls[0][0];
    for (const text of [FINGERPRINT, "key-a", "user-a", "client-a"])
      expect(copied).toContain(text);
  });

  it("writes the status chips in sentence case", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    expect(screen.getByText("Pending")).toBeInTheDocument();
    expect(screen.getByText("Expired")).toBeInTheDocument();
    expect(screen.queryByText("pending")).toBeNull();
    expect(screen.queryByText("expired")).toBeNull();
  });

  it("keeps Approve an outlined secondary; colour belongs to the confirm", () => {
    const consoleTheme = (outer) =>
      createTheme(outer, {
        components: { MuiButton: { defaultProps: { color: "inherit" } } },
      });
    render(
      <ThemeProvider theme={consoleTheme}>
        <ApprovalsTab gatewayId="gw" />
      </ThemeProvider>,
    );
    const approve = screen.getAllByRole("button", { name: "Approve" })[0];
    expect(approve.className).toMatch(/MuiButton-outlined/);
    expect(approve.className).not.toMatch(/MuiButton-contained/);
  });

  it("asks 'Approve tool call?' with one consequence line and an X", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getAllByRole("button", { name: "Approve" })[0]);
    const dialog = screen.getByRole("dialog", { name: "Approve tool call?" });
    for (const text of [FINGERPRINT, "key-a", "user-a", "client-a"])
      expect(dialog).not.toHaveTextContent(text);
    expect(dialog).toHaveTextContent("mock/delete_file");
    expect(
      within(dialog).getByRole("button", { name: "Close" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByRole("button", { name: "Cancel" }),
    ).toBeInTheDocument();
  });

  it("titles the deny dialog 'Deny tool call?'", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getAllByRole("button", { name: "Deny" })[0]);
    expect(
      screen.getByRole("dialog", { name: "Deny tool call?" }),
    ).toBeInTheDocument();
  });

  it("names the red deny action 'Deny request'", () => {
    render(<ApprovalsTab gatewayId="gw" />);
    fireEvent.click(screen.getAllByRole("button", { name: "Deny" })[0]);
    const dialog = screen.getByRole("dialog", { name: "Deny tool call?" });
    expect(
      within(dialog).getByRole("button", { name: "Deny request" }),
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByRole("button", { name: "Confirm denial" }),
    ).toBeNull();
  });
});
