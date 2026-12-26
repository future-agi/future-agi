import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestDetailDrawer from "../RequestDetailDrawer";

// A denied MCP tool call's drawer says it was denied, why in plain words
// (from its code and refusing layer only), which layer refused it, and the
// code. It never shows the free-form denial message (which may carry
// anything the caller sent) and has no bodies.

const { state } = vi.hoisted(() => ({ state: { detail: {} } }));

vi.mock("../hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../../guardrails/FeedbackWidget", () => ({
  default: () => <div>Feedback widget</div>,
}));

const FAKE_SECRET = "sk-live-FAKE0000000000000000secret";
const TOOL = "support-tools__lookup_order";

const DENIED = {
  id: "denied",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "agent_run_stopped",
  error_source: "gateway",
  error_category: "denied",
  error_message: `run stopped; Authorization: Bearer ${FAKE_SECRET}`,
  latency_ms: 3,
  input_tokens: 0,
  output_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-20T10:01:00Z",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: TOOL,
    mcp_server_id: "support-tools",
    denied_by: "run_guard",
    request_kind: "mcp_tool_call",
  },
  attempts: [],
};

const openDrawer = (detail) => {
  state.detail = detail;
  render(<RequestDetailDrawer open logId={detail.id} onClose={vi.fn()} />);
};

const drawerText = () => document.body.textContent;

describe("a denied tool call's drawer", () => {
  it("says Denied", () => {
    openDrawer(DENIED);
    expect(screen.getAllByText("Denied").length).toBeGreaterThan(0);
  });

  it("gives the plain-language reason", () => {
    openDrawer(DENIED);
    expect(
      screen.getByText(
        "This agent run was stopped, so the call was refused. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. Or the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope).",
      ),
    ).toBeInTheDocument();
  });

  it("names the layer that refused it", () => {
    openDrawer(DENIED);
    expect(drawerText()).toMatch(/Refused by:?\s*Run guard/);
  });

  it("shows the code", () => {
    openDrawer(DENIED);
    expect(screen.getByText("agent_run_stopped")).toBeInTheDocument();
  });

  it("never shows the denial message", () => {
    openDrawer(DENIED);
    expect(drawerText()).not.toContain(FAKE_SECRET);
    expect(drawerText()).not.toContain("run stopped; Authorization");
  });

  it("reads the layer's reason when the code has no sentence", () => {
    openDrawer({
      ...DENIED,
      error_code: "some_new_code",
      metadata: { ...DENIED.metadata, denied_by: "registry" },
    });
    expect(
      screen.getByText("The MCP registry refused this call."),
    ).toBeInTheDocument();
    expect(drawerText()).toMatch(/Refused by:?\s*MCP registry/);
    expect(drawerText()).not.toContain(FAKE_SECRET);
  });
});

describe("a gateway refusal without a category keeps today's drawer", () => {
  it("shows its status and message as before", () => {
    openDrawer({
      ...DENIED,
      id: "refused",
      model: "gpt-4o-mini",
      provider: "openai",
      status_code: 403,
      error_code: "decision_refused",
      error_category: null,
      error_message: "Forbidden",
      metadata: {},
    });
    expect(screen.getByRole("alert")).toHaveTextContent("Forbidden");
    expect(screen.getByTestId("error-source")).toHaveTextContent(
      /^Refused by the gateway$/,
    );
    expect(screen.queryByText("Denied")).toBeNull();
  });
});
