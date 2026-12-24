import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import {
  buildEmptyMcpAnalytics,
  buildMcpCallLogsHref,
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

const GW_URL = "/agentcc/gateways/gw-1/mcp-analytics/";
const ORG_URL = "/agentcc/mcp/analytics/";

const LIVE_PAYLOAD = {
  source: "live",
  range: "7d",
  scope: "all",
  summary: {
    total_calls: 42,
    success_rate: 95.2,
    p50_latency_ms: 88,
    p95_latency_ms: 210,
    guardrail_blocks: 1,
    errors: 1,
    unique_users: 3,
    unique_api_keys: 2,
    active_connectors: 2,
  },
  buckets: [
    {
      label: "Dec 04",
      total_calls: 4,
      success_calls: 4,
      errors: 0,
      guardrail_blocks: 0,
    },
    {
      label: "Dec 05",
      total_calls: 6,
      success_calls: 6,
      errors: 0,
      guardrail_blocks: 0,
    },
    {
      label: "Dec 06",
      total_calls: 5,
      success_calls: 5,
      errors: 0,
      guardrail_blocks: 0,
    },
    {
      label: "Dec 07",
      total_calls: 8,
      success_calls: 7,
      errors: 1,
      guardrail_blocks: 0,
    },
    {
      label: "Dec 08",
      total_calls: 7,
      success_calls: 7,
      errors: 0,
      guardrail_blocks: 0,
    },
    {
      label: "Dec 09",
      total_calls: 6,
      success_calls: 5,
      errors: 1,
      guardrail_blocks: 1,
    },
    {
      label: "Dec 10",
      total_calls: 6,
      success_calls: 6,
      errors: 0,
      guardrail_blocks: 0,
    },
  ],
  apps: [
    {
      id: "slack",
      name: "Slack",
      scope: "personal",
      calls: 28,
      success_rate: 96.4,
      p50_latency_ms: 74,
      guardrail_blocks: 0,
      errors: 1,
      top_tool: "slack_post_message",
    },
    {
      id: "hubspot",
      name: "HubSpot",
      scope: "workspace",
      calls: 14,
      success_rate: 92.9,
      p50_latency_ms: 112,
      guardrail_blocks: 1,
      errors: 0,
      top_tool: "hubspot_search_contacts",
    },
  ],
  by_user: [
    {
      user_id: "usr_1",
      user_label: "Alice",
      user_email: "alice@example.com",
      calls: 30,
      success_rate: 96.7,
      errors: 1,
      guardrail_blocks: 0,
      top_connector_id: "slack",
      top_connector: "Slack",
      top_tool: "slack_post_message",
      last_called_at: "2026-12-09T12:00:00Z",
    },
  ],
  by_api_key: [
    {
      api_key_id: "key_1",
      api_key_name: "Prod Agent Key",
      key_prefix: "fai_live_12",
      calls: 42,
      success_rate: 95.2,
      errors: 1,
      guardrail_blocks: 1,
      top_connector_id: "slack",
      top_connector: "Slack",
      top_tool: "slack_post_message",
      last_called_at: "2026-12-09T12:00:00Z",
    },
  ],
  recent_calls: [
    {
      id: 901,
      connector_id: "slack",
      connector_name: "Slack",
      tool: "slack_post_message",
      user_label: "Alice",
      api_key_name: "Prod Agent Key",
      outcome: "success",
      latency_ms: 68,
      called_at: "2026-12-09T12:00:00Z",
    },
  ],
};

describe("mcpAnalyticsData helpers", () => {
  it("returns honest zeroed live state with no fabricated numbers", () => {
    const empty = buildEmptyMcpAnalytics("7d", "all");
    expect(empty.source).toBe("live");
    expect(empty.summary.total_calls).toBe(0);
    expect(empty.summary.unique_users).toBe(0);
    expect(empty.summary.unique_api_keys).toBe(0);
    expect(empty.apps).toEqual([]);
    expect(empty.by_user).toEqual([]);
    expect(empty.by_api_key).toEqual([]);
    expect(empty.recent_calls).toEqual([]);
  });

  it("normalizes both gateway and org analytics URLs and call-log drilldown links", () => {
    expect(resolveMcpAnalyticsUrl("gw-1")).toBe(GW_URL);
    expect(resolveMcpAnalyticsUrl("")).toBe(ORG_URL);
    expect(resolveMcpAnalyticsUrl(undefined)).toBe(ORG_URL);

    const normalized = normalizeMcpAnalytics({ result: LIVE_PAYLOAD });
    expect(normalized.summary.total_calls).toBe(42);
    expect(normalized.apps).toHaveLength(2);
    expect(normalized.by_user).toHaveLength(1);
    expect(normalized.by_api_key).toHaveLength(1);
    expect(normalized.recent_calls).toHaveLength(1);

    expect(
      buildMcpCallLogsHref({
        connectorId: "slack",
        userId: "usr_1",
        apiKeyId: "key_1",
      }),
    ).toBe(
      "/dashboard/gateway/connectors?hub=calls&sub=log&connector_id=slack&user_id=usr_1&api_key_id=key_1",
    );
  });
});

const role = vi.hoisted(() => ({ canEdit: true }));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: role.canEdit }),
}));

// The status read tells the page if the deployment has the Call log on.
const answerWith = (callLog) => (url) =>
  Promise.resolve({
    data: {
      result: url.includes("mcp-status")
        ? { enabled: true, features: { tool_call_explorer: callLog } }
        : LIVE_PAYLOAD,
    },
  });

describe("McpAnalyticsDashboard", () => {
  beforeEach(() => {
    api.get.mockReset();
  });

  it("shows no way to the Call log when the deployment has it off", async () => {
    api.get.mockImplementation(answerWith(false));
    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);
    await screen.findByTestId("mcp-analytics-app-row-slack");
    const noCallLog = () => {
      expect(screen.queryByText("Open call log")).toBeNull();
      expect(screen.queryByText("View call logs")).toBeNull();
      expect(
        screen.queryByRole("columnheader", { name: "Call logs" }),
      ).toBeNull();
    };
    noCallLog();
    for (const breakdown of ["user", "api_key", "recent"]) {
      fireEvent.click(screen.getByTestId(`mcp-analytics-subtab-${breakdown}`));
      expect(await screen.findByRole("table")).toBeInTheDocument();
      noCallLog();
    }
  });

  it("renders live analytics KPIs, attribution sub-tabs, and View Call Logs drilldowns", async () => {
    const onViewCallLogs = vi.fn();
    api.get.mockImplementation(answerWith(true));

    renderMcp(
      <McpAnalyticsDashboard
        gatewayId="gw-1"
        onViewCallLogs={onViewCallLogs}
      />,
    );

    expect(
      await screen.findByTestId("mcp-analytics-kpi-strip"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent("42");
    expect(screen.getByTestId("mcp-kpi-latency")).toHaveTextContent("88 ms");
    expect(screen.getByTestId("mcp-kpi-p95-latency")).toHaveTextContent(
      "210 ms",
    );
    expect(screen.getByTestId("mcp-kpi-guardrails")).toHaveTextContent("1");
    expect(screen.getByTestId("mcp-kpi-actors")).toHaveTextContent(
      "3 users · 2 keys",
    );
    expect(JSON.parse(screen.getByTestId("chart").textContent)).toEqual([
      { name: "Successful calls", data: [4, 6, 5, 7, 7, 5, 6] },
      { name: "Errors & blocks", data: [0, 0, 0, 1, 0, 1, 0] },
    ]);
    expect(
      await screen.findByTestId("mcp-analytics-open-call-log-btn"),
    ).toBeInTheDocument();
    expect(
      screen.getByTestId("mcp-analytics-app-row-slack"),
    ).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith(GW_URL, {
      params: { range: "7d", scope: "all" },
    });

    // Click View Call Logs on a connector row
    fireEvent.click(
      screen.getByTestId("mcp-analytics-view-logs-connector-slack"),
    );
    expect(onViewCallLogs).toHaveBeenCalledWith({
      connectorId: "slack",
      range: "7d",
      scope: "all",
    });

    // Switch to By User tab & click View Call Logs
    fireEvent.click(screen.getByTestId("mcp-analytics-subtab-user"));
    expect(
      screen.getByTestId("mcp-analytics-row-user-usr_1"),
    ).toHaveTextContent("Alice");
    fireEvent.click(screen.getByTestId("mcp-analytics-view-logs-user-usr_1"));
    expect(onViewCallLogs).toHaveBeenCalledWith({
      connectorId: "slack",
      userId: "usr_1",
      apiKeyId: undefined,
      range: "7d",
      scope: "all",
    });

    // Switch to By API Key tab & click View Call Logs
    fireEvent.click(screen.getByTestId("mcp-analytics-subtab-api_key"));
    expect(
      screen.getByTestId("mcp-analytics-row-api_key-key_1"),
    ).toHaveTextContent("Prod Agent Key");
    fireEvent.click(
      screen.getByTestId("mcp-analytics-view-logs-api_key-key_1"),
    );
    expect(onViewCallLogs).toHaveBeenCalledWith({
      connectorId: "slack",
      userId: undefined,
      apiKeyId: "key_1",
      range: "7d",
      scope: "all",
    });

    // Switch to Recent Calls tab
    fireEvent.click(screen.getByTestId("mcp-analytics-subtab-recent"));
    expect(
      screen.getByTestId("mcp-analytics-recent-row-901"),
    ).toHaveTextContent("slack_post_message");

    // Change range & scope -> refetches with new params
    fireEvent.click(screen.getByTestId("mcp-analytics-range-30d"));
    fireEvent.click(screen.getByTestId("mcp-analytics-scope-workspace"));
    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(GW_URL, {
        params: { range: "30d", scope: "workspace" },
      }),
    );
  });

  it("tells a Member with no calls that the page counts only their own", async () => {
    role.canEdit = false;
    try {
      api.get.mockResolvedValue({ data: buildEmptyMcpAnalytics("7d", "all") });
      renderMcp(<McpAnalyticsDashboard />);
      expect(
        await screen.findByText(
          "No tool call is recorded for you in the selected range. Only an organization Owner or Admin sees other people's calls.",
        ),
      ).toBeInTheDocument();
    } finally {
      role.canEdit = true;
    }
  });

  it("shows a call that waits for an approval as held, not as an error", async () => {
    const [call] = LIVE_PAYLOAD.recent_calls;
    const recent_calls = [
      { ...call, id: 1, outcome: undefined, status: "held_for_approval" },
      { ...call, id: 2, outcome: undefined, status: "denied" },
    ];
    api.get.mockResolvedValue({
      data: { result: { ...LIVE_PAYLOAD, recent_calls } },
    });
    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);
    fireEvent.click(await screen.findByTestId("mcp-analytics-subtab-recent"));

    const chip = (label) => screen.getByText(label).parentElement;
    expect(chip("Held for approval")).toBeVisible();
    // Another tone than a refusal: the chip's style is another one.
    expect(chip("Held for approval").className).not.toBe(
      chip("Denied").className,
    );
  });

  it("uses org-level /agentcc/mcp/analytics/ when gatewayId is absent and shows honest empty state", async () => {
    api.get.mockResolvedValue({ data: buildEmptyMcpAnalytics("7d", "all") });

    renderMcp(<McpAnalyticsDashboard />);

    expect(
      await screen.findByTestId("mcp-analytics-empty"),
    ).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith(ORG_URL, {
      params: { range: "7d", scope: "all" },
    });
    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent("0");
    // Must NEVER fabricate fake Slack 4210 traffic
    expect(screen.queryByText(/4,210|4210/)).toBeNull();
  });

  it("shows an honest error alert with retry instead of fake preview numbers when the request fails", async () => {
    api.get.mockRejectedValue(new Error("500"));

    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);

    expect(
      await screen.findByTestId("mcp-analytics-error"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("mcp-analytics-retry-btn")).toBeInTheDocument();
    expect(screen.queryByText(/Slack|HubSpot|4,210/)).toBeNull();
  });

  it("asks for a shorter time range when the query took too long", async () => {
    const detail = "This took too long. Choose a shorter time range.";
    api.get.mockRejectedValue({
      statusCode: 400,
      code: "query_timeout",
      detail,
    });

    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);

    expect(await screen.findByTestId("mcp-analytics-error")).toHaveTextContent(
      detail,
    );
  });
});
