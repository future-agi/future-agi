import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { GatewayContext } from "../../context/GatewayContext";
import RequestDetailDrawer from "../RequestDetailDrawer";

// A denied MCP tool call's log row carries the key's id but not its name
// (auth_key_name is written only on model requests), so the drawer names the
// key from the gateway's key list, as Tool calls does, rather than calling a
// named key "Unnamed key".

const { state, keys } = vi.hoisted(() => ({
  state: { detail: {} },
  keys: { calledWith: [] },
}));

vi.mock("../hooks/useRequestDetail", () => ({
  default: () => ({
    data: { result: state.detail },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("../../keys/hooks/useApiKeys", () => ({
  useApiKeys: (gatewayId) => {
    keys.calledWith.push(gatewayId);
    return {
      data: [
        { gatewayKeyId: "key_walk", name: "walk-key-mx1qbxah" },
        { gatewayKeyId: "key_other", name: "" },
      ],
    };
  },
}));

vi.mock("../../guardrails/FeedbackWidget", () => ({
  default: () => <div>Feedback widget</div>,
}));

const denied = (overrides = {}) => ({
  id: "denied",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "policy_unavailable",
  error_source: "gateway",
  error_category: "denied",
  latency_ms: 0,
  input_tokens: 0,
  output_tokens: 0,
  cost: "0.000000",
  started_at: "2026-11-20T10:01:00Z",
  api_key_id: "key_walk",
  metadata: {
    mcp_tool_call_id: "evt_01",
    mcp_tool: "mock__echo",
    mcp_server_id: "mock",
    denied_by: "run_guard",
    request_kind: "mcp_tool_call",
  },
  attempts: [],
  ...overrides,
});

const openDrawer = (detail) => {
  state.detail = detail;
  render(
    <GatewayContext.Provider value={{ gatewayId: "gw-1" }}>
      <RequestDetailDrawer open logId={detail.id} onClose={vi.fn()} />
    </GatewayContext.Provider>,
  );
};

describe("the API key on a denied tool call's drawer", () => {
  it("names the key from the gateway's key list when the row has no key name", () => {
    openDrawer(denied());
    expect(screen.getByText("walk-key-mx1qbxah")).toBeInTheDocument();
    expect(screen.queryByText("Unnamed key")).toBeNull();
    expect(keys.calledWith).toContain("gw-1");
  });

  it("still reads Unnamed key for a key that has no name", () => {
    openDrawer(denied({ api_key_id: "key_other" }));
    expect(screen.getByText("Unnamed key")).toBeInTheDocument();
  });

  it("keeps the name the row was logged with", () => {
    openDrawer(
      denied({
        metadata: { ...denied().metadata, auth_key_name: "logged-name" },
      }),
    );
    expect(screen.getByText("logged-name")).toBeInTheDocument();
  });
});
