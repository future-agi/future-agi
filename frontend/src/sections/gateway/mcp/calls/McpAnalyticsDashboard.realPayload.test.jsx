import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import {
  normalizeMcpAnalytics,
  resolveMcpAnalyticsUrl,
} from "./mcpAnalyticsData";
import McpAnalyticsDashboard from "./McpAnalyticsDashboard";

vi.mock("react-apexcharts", () => ({
  default: ({ series }) => (
    <output data-testid="chart">{JSON.stringify(series)}</output>
  ),
}));

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: api.get } };
});

// Recorded directly from Django MCPAnalyticsView responses for /agentcc/gateways/<gateway_id>/mcp-analytics/.
const RECORDED_GATEWAY_RESPONSES = {
  "gwAlpha": {
    "source": "live",
    "range": "7d",
    "scope": "all",
    "gateway_id": "gw-alpha",
    "summary": {
      "total_calls": 5,
      "success_rate": 80.0,
      "p50_latency_ms": 80,
      "p95_latency_ms": 190,
      "guardrail_blocks": 1,
      "errors": 0,
      "error_count": 0,
      "unique_users": 1,
      "unique_api_keys": 1,
      "active_connectors": 2,
      "estimated_spend_usd": 0.36,
      "byo_calls": 3,
      "managed_oauth_calls": 2
    },
    "buckets": [
      {
        "ts": "2026-12-10T00:00:00Z",
        "label": "Dec 10",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-11T00:00:00Z",
        "label": "Dec 11",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-12T00:00:00Z",
        "label": "Dec 12",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-13T00:00:00Z",
        "label": "Dec 13",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-14T00:00:00Z",
        "label": "Dec 14",
        "total_calls": 1,
        "success_calls": 1,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 80,
        "p95_latency_ms": 80
      },
      {
        "ts": "2026-12-15T00:00:00Z",
        "label": "Dec 15",
        "total_calls": 2,
        "success_calls": 1,
        "errors": 0,
        "guardrail_blocks": 1,
        "p50_latency_ms": 128,
        "p95_latency_ms": 190
      },
      {
        "ts": "2026-12-16T00:00:00Z",
        "label": "Dec 16",
        "total_calls": 2,
        "success_calls": 2,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 80,
        "p95_latency_ms": 120
      }
    ],
    "apps": [
      {
        "id": "github",
        "name": "Github",
        "scope": "personal",
        "calls": 3,
        "success_rate": 100.0,
        "p50_latency_ms": 65,
        "p95_latency_ms": 80,
        "guardrail_blocks": 0,
        "errors": 0,
        "top_tool": "create_issue",
        "unique_users": 1,
        "unique_api_keys": 1
      },
      {
        "id": "slack",
        "name": "Slack",
        "scope": "personal",
        "calls": 2,
        "success_rate": 50.0,
        "p50_latency_ms": 155,
        "p95_latency_ms": 190,
        "guardrail_blocks": 1,
        "errors": 0,
        "top_tool": "post_message",
        "unique_users": 1,
        "unique_api_keys": 1
      }
    ],
    "top_apps": [
      {
        "id": "github",
        "name": "Github",
        "scope": "personal",
        "calls": 3,
        "success_rate": 100.0,
        "p50_latency_ms": 65,
        "p95_latency_ms": 80,
        "guardrail_blocks": 0,
        "errors": 0,
        "top_tool": "create_issue",
        "unique_users": 1,
        "unique_api_keys": 1
      },
      {
        "id": "slack",
        "name": "Slack",
        "scope": "personal",
        "calls": 2,
        "success_rate": 50.0,
        "p50_latency_ms": 155,
        "p95_latency_ms": 190,
        "guardrail_blocks": 1,
        "errors": 0,
        "top_tool": "post_message",
        "unique_users": 1,
        "unique_api_keys": 1
      }
    ],
    "top_clients": [
      {
        "client_id": "desktop-mcp",
        "name": "Desktop Mcp",
        "calls": 5,
        "success_rate": 80.0,
        "errors": 0,
        "guardrail_blocks": 1,
        "p50_latency_ms": 80,
        "p95_latency_ms": 190
      }
    ],
    "by_user": [
      {
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "email": "ops@acme.example",
        "display_name": "Ava Ops",
        "calls": 5,
        "success_rate": 80.0,
        "errors": 0,
        "guardrail_blocks": 1,
        "top_connector": "github",
        "top_tool": "create_issue",
        "last_called_at": "2026-12-16T14:00:00Z"
      }
    ],
    "by_api_key": [
      {
        "api_key_id": "gw_key_prod",
        "key_name": "Prod MCP Key",
        "key_prefix": "fai_prod_9a",
        "calls": 5,
        "success_rate": 80.0,
        "errors": 0,
        "guardrail_blocks": 1,
        "top_connector": "github",
        "top_tool": "create_issue",
        "last_called_at": "2026-12-16T14:00:00Z"
      }
    ],
    "recent_calls": [
      {
        "id": 139,
        "created_at": "2026-12-16T14:00:00Z",
        "connector_id": "slack",
        "connector_name": "Slack",
        "tool_name": "post_message",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "ok",
        "decision": "allow",
        "latency_ms": 120,
        "error_code": ""
      },
      {
        "id": 136,
        "created_at": "2026-12-16T14:00:00Z",
        "connector_id": "github",
        "connector_name": "Github",
        "tool_name": "create_issue",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "ok",
        "decision": "allow",
        "latency_ms": 40,
        "error_code": ""
      },
      {
        "id": 140,
        "created_at": "2026-12-15T14:00:00Z",
        "connector_id": "slack",
        "connector_name": "Slack",
        "tool_name": "post_message",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "blocked",
        "decision": "deny",
        "latency_ms": 190,
        "error_code": "policy_denied"
      },
      {
        "id": 137,
        "created_at": "2026-12-15T14:00:00Z",
        "connector_id": "github",
        "connector_name": "Github",
        "tool_name": "create_issue",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "ok",
        "decision": "allow",
        "latency_ms": 65,
        "error_code": ""
      },
      {
        "id": 138,
        "created_at": "2026-12-14T14:00:00Z",
        "connector_id": "github",
        "connector_name": "Github",
        "tool_name": "create_issue",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "ok",
        "decision": "allow",
        "latency_ms": 80,
        "error_code": ""
      }
    ]
  },
  "gwBeta": {
    "source": "live",
    "range": "7d",
    "scope": "all",
    "gateway_id": "gw-beta",
    "summary": {
      "total_calls": 3,
      "success_rate": 66.7,
      "p50_latency_ms": 50,
      "p95_latency_ms": 480,
      "guardrail_blocks": 0,
      "errors": 1,
      "error_count": 1,
      "unique_users": 1,
      "unique_api_keys": 1,
      "active_connectors": 1,
      "estimated_spend_usd": 0.03,
      "byo_calls": 3,
      "managed_oauth_calls": 0
    },
    "buckets": [
      {
        "ts": "2026-12-10T00:00:00Z",
        "label": "Dec 10",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-11T00:00:00Z",
        "label": "Dec 11",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-12T00:00:00Z",
        "label": "Dec 12",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-13T00:00:00Z",
        "label": "Dec 13",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-14T00:00:00Z",
        "label": "Dec 14",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-15T00:00:00Z",
        "label": "Dec 15",
        "total_calls": 0,
        "success_calls": 0,
        "errors": 0,
        "guardrail_blocks": 0,
        "p50_latency_ms": 0,
        "p95_latency_ms": 0
      },
      {
        "ts": "2026-12-16T00:00:00Z",
        "label": "Dec 16",
        "total_calls": 3,
        "success_calls": 2,
        "errors": 1,
        "guardrail_blocks": 0,
        "p50_latency_ms": 50,
        "p95_latency_ms": 480
      }
    ],
    "apps": [
      {
        "id": "linear",
        "name": "Linear",
        "scope": "workspace",
        "calls": 3,
        "success_rate": 66.7,
        "p50_latency_ms": 50,
        "p95_latency_ms": 480,
        "guardrail_blocks": 0,
        "errors": 1,
        "top_tool": "list_issues",
        "unique_users": 1,
        "unique_api_keys": 1
      }
    ],
    "top_apps": [
      {
        "id": "linear",
        "name": "Linear",
        "scope": "workspace",
        "calls": 3,
        "success_rate": 66.7,
        "p50_latency_ms": 50,
        "p95_latency_ms": 480,
        "guardrail_blocks": 0,
        "errors": 1,
        "top_tool": "list_issues",
        "unique_users": 1,
        "unique_api_keys": 1
      }
    ],
    "top_clients": [
      {
        "client_id": "cursor",
        "name": "Cursor",
        "calls": 3,
        "success_rate": 66.7,
        "errors": 1,
        "guardrail_blocks": 0,
        "p50_latency_ms": 50,
        "p95_latency_ms": 480
      }
    ],
    "by_user": [
      {
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "email": "ops@acme.example",
        "display_name": "Ava Ops",
        "calls": 3,
        "success_rate": 66.7,
        "errors": 1,
        "guardrail_blocks": 0,
        "top_connector": "linear",
        "top_tool": "list_issues",
        "last_called_at": "2026-12-16T14:00:00Z"
      }
    ],
    "by_api_key": [
      {
        "api_key_id": "gw_key_prod",
        "key_name": "Prod MCP Key",
        "key_prefix": "fai_prod_9a",
        "calls": 3,
        "success_rate": 66.7,
        "errors": 1,
        "guardrail_blocks": 0,
        "top_connector": "linear",
        "top_tool": "list_issues",
        "last_called_at": "2026-12-16T14:00:00Z"
      }
    ],
    "recent_calls": [
      {
        "id": 141,
        "created_at": "2026-12-16T14:00:00Z",
        "connector_id": "linear",
        "connector_name": "Linear",
        "tool_name": "list_issues",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "ok",
        "decision": "allow",
        "latency_ms": 30,
        "error_code": ""
      },
      {
        "id": 142,
        "created_at": "2026-12-16T12:00:00Z",
        "connector_id": "linear",
        "connector_name": "Linear",
        "tool_name": "list_issues",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "ok",
        "decision": "allow",
        "latency_ms": 50,
        "error_code": ""
      },
      {
        "id": 143,
        "created_at": "2026-12-16T10:00:00Z",
        "connector_id": "linear",
        "connector_name": "Linear",
        "tool_name": "list_issues",
        "api_key_id": "gw_key_prod",
        "api_key_name": "Prod MCP Key",
        "user_id": "c4400113-1747-4bbf-ab7e-4536332271c9",
        "user_email": "ops@acme.example",
        "status": "error",
        "decision": "allow",
        "latency_ms": 480,
        "error_code": "upstream_timeout"
      }
    ]
  }
};

describe("McpAnalyticsDashboard against recorded real Django payloads", () => {
  beforeEach(() => {
    api.get.mockReset();
    api.get.mockImplementation((url) => {
      if (url.includes("/gateways/gw-alpha/")) {
        return Promise.resolve({ data: RECORDED_GATEWAY_RESPONSES.gwAlpha });
      }
      if (url.includes("/gateways/gw-beta/")) {
        return Promise.resolve({ data: RECORDED_GATEWAY_RESPONSES.gwBeta });
      }
      return Promise.resolve({ data: RECORDED_GATEWAY_RESPONSES.gwAlpha });
    });
  });

  it("normalizes backend buckets, p95 latency, spend, top_clients, and call-mode counts", () => {
    const normalized = normalizeMcpAnalytics(RECORDED_GATEWAY_RESPONSES.gwAlpha);
    expect(normalized.summary.p95_latency_ms).toBe(190);
    expect(normalized.summary.estimated_spend_usd).toBe(0.36);
    expect(normalized.summary.byo_calls).toBe(3);
    expect(normalized.summary.managed_oauth_calls).toBe(2);
    expect(normalized.buckets).toHaveLength(7);
    expect(normalized.top_clients).toHaveLength(1);
    expect(normalized.top_clients[0]).toMatchObject({
      client_id: "desktop-mcp",
      calls: 5,
      p95_latency_ms: 190,
    });
  });

  it("renders trend chart series, p95 tile, and distinct per-gateway stats for real payloads", async () => {
    const { rerender } = renderMcp(<McpAnalyticsDashboard gatewayId="gw-alpha" />);

    expect(
      await screen.findByTestId("mcp-analytics-kpi-strip"),
    ).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith(resolveMcpAnalyticsUrl("gw-alpha"), {
      params: { range: "7d", scope: "all" },
    });

    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent("5");
    expect(screen.getByTestId("mcp-kpi-p95-latency")).toHaveTextContent(
      "190 ms",
    );
    expect(screen.getByTestId("mcp-kpi-guardrails")).toHaveTextContent("1");
    expect(screen.getByTestId("mcp-analytics-trend-chart")).toBeInTheDocument();
    expect(JSON.parse(screen.getByTestId("chart").textContent)).toEqual([
      { name: "Successful calls", data: [0, 0, 0, 0, 1, 1, 2] },
      { name: "Errors & blocks", data: [0, 0, 0, 0, 0, 1, 0] },
    ]);
    expect(
      screen.getByTestId("mcp-analytics-app-row-github"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("mcp-analytics-app-row-slack")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("mcp-analytics-subtab-user"));
    expect(
      screen.getByTestId(
        "mcp-analytics-row-user-" +
          RECORDED_GATEWAY_RESPONSES.gwAlpha.by_user[0].user_id,
      ),
    ).toHaveTextContent("Ava Ops");

    fireEvent.click(screen.getByTestId("mcp-analytics-subtab-api_key"));
    expect(
      screen.getByTestId("mcp-analytics-row-api_key-gw_key_prod"),
    ).toHaveTextContent("Prod MCP Key");

    fireEvent.click(screen.getByTestId("mcp-analytics-subtab-recent"));
    expect(
      screen.getByTestId(
        "mcp-analytics-recent-row-" +
          RECORDED_GATEWAY_RESPONSES.gwAlpha.recent_calls[0].id,
      ),
    ).toHaveTextContent("post_message");

    // Switching gatewayId fetches the second gateway and updates chart & p95 tile.
    rerender(<McpAnalyticsDashboard gatewayId="gw-beta" />);

    await waitFor(() =>
      expect(screen.getByTestId("mcp-kpi-p95-latency")).toHaveTextContent(
        "480 ms",
      ),
    );
    expect(api.get).toHaveBeenCalledWith(resolveMcpAnalyticsUrl("gw-beta"), {
      params: { range: "7d", scope: "all" },
    });
    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent("3");
    expect(JSON.parse(screen.getByTestId("chart").textContent)).toEqual([
      { name: "Successful calls", data: [0, 0, 0, 0, 0, 0, 2] },
      { name: "Errors & blocks", data: [0, 0, 0, 0, 0, 0, 1] },
    ]);
  });
});
