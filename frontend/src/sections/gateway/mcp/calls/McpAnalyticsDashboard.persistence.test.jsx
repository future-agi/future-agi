import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { useLocation } from "react-router-dom";
import { render, screen } from "src/utils/test-utils";
import McpAnalyticsDashboard from "./McpAnalyticsDashboard";
import { buildMcpCallLogsHref } from "./mcpAnalyticsData";
import { RANGES, toolCallParams, EMPTY_FILTERS } from "./toolCalls";

const mockUseMcpAnalytics = vi.fn();

vi.mock("./mcpAnalyticsData", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useMcpAnalytics: (...args) => mockUseMcpAnalytics(...args),
  };
});

vi.mock("../hooks/useMCPToolCallFeatures", () => ({
  useMCPToolCallFeatures: () => ({ explorer: true }),
}));

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-search">{loc.search}</div>;
}

describe("McpAnalyticsDashboard URL persistence and Call Log handoff", () => {
  beforeEach(() => {
    window.history.pushState(
      {},
      "",
      "/dashboard/gateway/connectors?hub=calls&range=30d&scope=personal&breakdown=recent",
    );
    mockUseMcpAnalytics.mockReturnValue({
      data: {
        summary: {
          total_calls: 5,
          success_rate: 100,
          error_count: 0,
          p50_latency_ms: 40,
          p95_latency_ms: 90,
        },
        buckets: [],
        apps: [
          {
            connector_id: "slack",
            name: "Slack",
            total_calls: 5,
            success_rate: 100,
            error_count: 0,
          },
        ],
        by_user: [
          {
            user_id: "u1",
            user_label: "Alice",
            total_calls: 5,
            success_rate: 100,
            error_count: 0,
          },
        ],
        by_api_key: [],
        recent_calls: [
          {
            id: "call-9",
            connector_id: "slack",
            tool_name: "post_message",
            outcome: "success",
            latency_ms: 35,
          },
        ],
      },
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });
  });

  afterEach(() => {
    window.history.pushState({}, "", "/");
  });

  it("restores range, scope, and breakdown from URL and forwards range & scope to Call Log links", () => {
    render(
      <>
        <McpAnalyticsDashboard gatewayId="gw-1" />
        <LocationProbe />
      </>,
    );

    expect(mockUseMcpAnalytics).toHaveBeenCalledWith(
      "gw-1",
      expect.objectContaining({ range: "30d", scope: "personal" }),
    );
    const recentLink = screen.getByTestId("mcp-analytics-recent-view-call-9");
    expect(recentLink.getAttribute("href")).toContain("range=30d");
    expect(recentLink.getAttribute("href")).toContain("scope=personal");

    const headerLink = screen.getByTestId("mcp-analytics-open-call-log-btn");
    expect(headerLink.getAttribute("href")).toContain("range=30d");
    expect(headerLink.getAttribute("href")).toContain("scope=personal");
  });

  it("hands range and scope to onViewCallLogs from the header Open Call Log button", () => {
    const onViewCallLogs = vi.fn();
    render(
      <McpAnalyticsDashboard
        gatewayId="gw-1"
        onViewCallLogs={onViewCallLogs}
      />,
    );
    screen.getByTestId("mcp-analytics-open-call-log-btn").click();
    expect(onViewCallLogs).toHaveBeenCalledWith(
      expect.objectContaining({ range: "30d", scope: "personal" }),
    );
  });

  it("builds Call Log hrefs with range and scope and supports 30d + scope in toolCalls helpers", () => {
    const href = buildMcpCallLogsHref({
      connectorId: "slack",
      range: "30d",
      scope: "workspace",
    });
    expect(href).toContain("connector_id=slack");
    expect(href).toContain("range=30d");
    expect(href).toContain("scope=workspace");
    expect(RANGES.some((r) => r.value === "30d")).toBe(true);
    const params = toolCallParams(
      { ...EMPTY_FILTERS, range: "30d", scope: "personal" },
      new Date("2026-12-13T00:00:00Z"),
    );
    expect(params.scope).toBe("personal");
    expect(params.from).toBeTruthy();
  });
});
