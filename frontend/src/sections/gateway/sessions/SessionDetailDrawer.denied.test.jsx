import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { HelmetProvider } from "react-helmet-async";
import SessionDetailDrawer from "./SessionDetailDrawer";

// A session's requests include its denied MCP tool calls (the gateway
// projects each one into the Logs). The drawer reads each row's status
// through statusOf, so a denied call reads "Denied", never "0".

const queries = vi.hoisted(() => ({ detail: {}, requests: {} }));
vi.mock("./hooks/useSessions", () => ({
  useSessionDetail: () => queries.detail,
  useSessionRequests: () => queries.requests,
}));

beforeEach(() => {
  queries.detail = {
    // agentcc/serializers/session.py, plus views/session.py's stats.
    data: {
      id: "session-row-id",
      organization: "org-1",
      session_id: "gateway-session-1",
      name: "Gateway Session",
      status: "active",
      metadata: {},
      created_at: "2026-11-20T10:00:00Z",
      updated_at: "2026-11-20T10:00:00Z",
      stats: {
        request_count: 2,
        priced_request_count: 2,
        unpriced_request_count: 0,
        total_cost: "0.001000",
        total_tokens: 42,
        avg_latency_ms: 12,
      },
    },
    isLoading: false,
    isFetching: false,
    error: null,
    refetch: vi.fn().mockResolvedValue({}),
  };
  queries.requests = {
    data: [
      {
        id: "denied-row-id",
        request_id: "mcp_evt_01",
        model: "",
        provider: "mcp",
        status_code: 0,
        is_error: true,
        error_code: "agent_run_stopped",
        error_source: "gateway",
        error_category: "denied",
        latency_ms: 2,
        total_tokens: 0,
        cost: "0",
        started_at: "2026-11-20T10:01:00Z",
        metadata: {
          mcp_tool: "support-tools__lookup_order",
          denied_by: "run_guard",
        },
      },
      {
        id: "limited-row-id",
        model: "gpt-4o-mini",
        provider: "openai",
        status_code: 429,
        is_error: true,
        latency_ms: 5,
        total_tokens: 0,
        started_at: "2026-11-20T10:02:00Z",
      },
    ],
    isLoading: false,
    isFetching: false,
    error: null,
    refetch: vi.fn().mockResolvedValue({}),
  };
});

describe("a session's drawer with a denied tool call", () => {
  it("reads Denied for the denied call and keeps the 429", () => {
    render(
      <HelmetProvider>
        <SessionDetailDrawer
          open
          sessionId="session-row-id"
          onClose={vi.fn()}
        />
      </HelmetProvider>,
    );
    const list = screen.getByRole("list", { name: "Requests in this session" });
    const [denied, limited] = within(list).getAllByRole("listitem");
    expect(within(denied).getByText("Denied")).toBeInTheDocument();
    expect(within(denied).queryByText(/^0$/)).toBeNull();
    expect(within(limited).getByText("429")).toBeInTheDocument();
    expect(within(limited).queryByText("Denied")).toBeNull();
  });
});
