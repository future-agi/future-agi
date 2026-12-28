import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import PlaygroundTab from "./PlaygroundTab";

const state = vi.hoisted(() => ({
  tools: [],
  callLog: true,
  mutate: vi.fn(),
}));

vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "usr-1" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1", orgLevel: 15 }),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));
vi.mock("../hooks/useMCPConfig", () => ({
  useMCPStatus: () => ({
    data: { enabled: true, features: { tool_call_explorer: state.callLog } },
  }),
  useMCPTools: () => ({
    data: state.tools,
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
  useTestMCPTool: () => ({
    mutate: state.mutate,
    isPending: false,
  }),
}));
vi.mock("../components/McpIcon", () => ({ default: () => null }));
vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: ({ open, traceId }) =>
    open ? <div data-testid="trace-drawer-mock">Trace {traceId}</div> : null,
}));

const renderPlayground = (
  initialEntry = "/dashboard/gateway/mcp?tab=playground",
) =>
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <ThemeProvider theme={createTheme()}>
        <PlaygroundTab gatewayId="gw-1" active />
      </ThemeProvider>
    </MemoryRouter>,
  );

describe("PlaygroundTab 10x tool inspector & traceAI integration", () => {
  beforeEach(() => {
    state.mutate.mockReset();
    state.tools = [
      {
        name: "github__delete_branch",
        server_id: "github",
        upstream_name: "delete_branch",
        description: "Delete a remote branch.",
        annotations: {
          readOnlyHint: false,
          destructiveHint: true,
          idempotentHint: false,
        },
        inputSchema: {
          type: "object",
          properties: {
            repo: { type: "string", description: "Repository name" },
            branch: { type: "string", description: "Branch name" },
          },
          required: ["repo", "branch"],
        },
      },
      {
        name: "github__list_issues",
        server_id: "github",
        upstream_name: "list_issues",
        description: "List repository issues.",
        annotations: {
          readOnlyHint: true,
          destructiveHint: false,
          idempotentHint: true,
        },
        inputSchema: {
          type: "object",
          properties: {
            repo: { type: "string", description: "Repository name" },
          },
          required: ["repo"],
        },
      },
    ];
  });

  it("shows governance posture badges and allows toggling to parameter form for any MCP tool", () => {
    renderPlayground(
      "/dashboard/gateway/mcp?tab=playground&tool=github__delete_branch",
    );
    expect(screen.getByText("Destructive")).toBeInTheDocument();
    const toggleBtn = screen.getByRole("button", { name: "Edit as a form" });
    fireEvent.click(toggleBtn);
    expect(
      screen.getByRole("button", { name: "Edit as JSON" }),
    ).toBeInTheDocument();
    expect(screen.getByLabelText(/Branch/i)).toBeInTheDocument();
  });

  it("offers no way to the Call log when the deployment has it off", () => {
    state.callLog = false;
    state.mutate.mockImplementation((_req, { onSuccess }) => {
      onSuccess({
        is_error: false,
        duration_ms: 29,
        server_id: "github",
        content: [{ type: "text", text: "done" }],
      });
    });
    try {
      renderPlayground(
        "/dashboard/gateway/mcp?tab=playground&tool=github__list_issues",
      );
      fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
        target: { value: '{"repo":"omega"}' },
      });
      fireEvent.click(screen.getByRole("button", { name: "Run" }));
      expect(
        screen.getByRole("button", { name: "Copy result JSON" }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("link", { name: "View in Tool calls" }),
      ).toBeNull();
    } finally {
      state.callLog = true;
    }
  });

  it("exposes Open trace, Copy result JSON, and View in Tool calls after running a tool", async () => {
    state.mutate.mockImplementation((_req, { onSuccess }) => {
      onSuccess({
        is_error: false,
        duration_ms: 29,
        server_id: "github",
        trace_id: "tr_omega_99",
        content: [{ type: "text", text: '{"issues":[]}' }],
      });
    });

    renderPlayground(
      "/dashboard/gateway/mcp?tab=playground&tool=github__list_issues",
    );
    expect(screen.getByText("Read-only")).toBeInTheDocument();
    expect(screen.getByText("Idempotent")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Arguments (JSON)"), {
      target: { value: '{"repo":"omega"}' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run" }));

    expect(
      screen.getByRole("button", { name: "Open trace" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy result JSON" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "View in Tool calls" }),
    ).toHaveAttribute("href", "/dashboard/gateway/mcp?tab=calls&sub=log");

    fireEvent.click(screen.getByRole("button", { name: "Open trace" }));
    expect(await screen.findByTestId("trace-drawer-mock")).toHaveTextContent(
      "Trace tr_omega_99",
    );
  });
});
