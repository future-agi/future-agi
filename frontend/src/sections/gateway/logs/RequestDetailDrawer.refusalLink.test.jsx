import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import RequestDetailDrawer from "./RequestDetailDrawer";

// A refused request's drawer links to the setting that refused it, when a
// settings page names it.

const { state } = vi.hoisted(() => ({ state: { detail: {} } }));

vi.mock("./hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../guardrails/FeedbackWidget", () => ({
  default: () => <div>Feedback widget</div>,
}));

const BASE = "/dashboard/gateway/settings";

const denied = (code, by, extra = {}) => ({
  id: "denied",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: code,
  error_source: "gateway",
  error_category: "denied",
  latency_ms: 3,
  input_tokens: 0,
  output_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-20T10:01:00Z",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: "support-tools__lookup_order",
    mcp_server_id: "support-tools",
    denied_by: by,
    request_kind: "mcp_tool_call",
  },
  attempts: [],
  ...extra,
});

const modelRefusal = (id, message) => ({
  id,
  request_id: "req-1",
  model: "gpt-4o",
  provider: "openai",
  status_code: 403,
  is_error: true,
  error_code: "model_not_permitted",
  error_message: message,
  latency_ms: 3,
  input_tokens: 0,
  output_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-20T10:01:00Z",
  metadata: {},
  attempts: [],
});

const open = (detail) => {
  state.detail = detail;
  render(<RequestDetailDrawer open logId={detail.id} onClose={vi.fn()} />);
};

const link = () => screen.queryByTestId("refusal-settings-link");

describe("refusal settings link in the request drawer", () => {
  it("opens the run guard limit for a run guard refusal", () => {
    open(denied("agent_envelope_exceeded", "run_guard"));
    expect(link().getAttribute("href")).toBe(
      `${BASE}?tab=run-guard&limit=max_calls`,
    );
    expect(link()).toHaveTextContent("Open the run guard limit");
  });

  it("opens the deny rules page for a tool denial with no message", () => {
    open(denied("tool_denied", "policy"));
    expect(link().getAttribute("href")).toBe(`${BASE}?tab=deny-rules`);
  });

  it("offers no link for a budget refusal", () => {
    open(denied("tool_budget_exhausted", "budget"));
    expect(link()).toBeNull();
  });

  it("offers no link for a guardrail refusal", () => {
    open(denied("tool_call_blocked", "policy"));
    expect(link()).toBeNull();
  });

  it("opens the managed model deny list for a managed model refusal", () => {
    open(
      modelRefusal(
        "managed",
        "your organization's managed_models policy does not allow gpt-4o",
      ),
    );
    expect(link().getAttribute("href")).toBe(
      `${BASE}?tab=deny-rules&list=managed_models.deny_models&item=gpt-4o`,
    );
  });

  it("offers no link for a key model refusal", () => {
    open(modelRefusal("key", "API key does not have access to model: gpt-4o"));
    expect(link()).toBeNull();
  });
});
