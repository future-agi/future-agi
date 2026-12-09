import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import { buildFallbackMcpAnalytics } from "./mcpAnalyticsData";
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

const URL = "/agentcc/gateways/gw-1/mcp-analytics/";

describe("buildFallbackMcpAnalytics", () => {
  it("filters apps by scope and scales by range", () => {
    const personal = buildFallbackMcpAnalytics("7d", "personal");
    expect(personal.top_apps.every((a) => a.scope === "personal")).toBe(true);
    const workspace = buildFallbackMcpAnalytics("7d", "workspace");
    expect(workspace.top_apps.every((a) => a.scope === "workspace")).toBe(true);
    const day = buildFallbackMcpAnalytics("24h", "all");
    const month = buildFallbackMcpAnalytics("30d", "all");
    expect(month.summary.total_calls).toBeGreaterThan(day.summary.total_calls);
    expect(day.buckets).toHaveLength(6);
    expect(month.top_clients.map((c) => c.id)).toContain("claude-code");
  });
});

describe("McpAnalyticsDashboard", () => {
  beforeEach(() => {
    api.get.mockReset();
  });

  it("renders live analytics and refetches with range and scope params", async () => {
    api.get.mockImplementation(async (url, { params }) => {
      if (url !== URL) throw new Error(`unexpected ${url}`);
      const live = buildFallbackMcpAnalytics(params.range, params.scope);
      return { data: { result: live } };
    });
    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);

    expect(await screen.findByTestId("mcp-analytics-kpi-strip")).toBeInTheDocument();
    expect(screen.getByTestId("mcp-analytics-trend-chart")).toBeInTheDocument();
    expect(screen.getByTestId("mcp-analytics-top-apps")).toHaveTextContent("Higgsfield AI");
    expect(screen.getByTestId("mcp-analytics-top-clients")).toHaveTextContent("Claude Code");
    expect(screen.queryByTestId("mcp-analytics-preview-notice")).toBeNull();
    expect(api.get).toHaveBeenCalledWith(URL, { params: { range: "7d", scope: "all" } });

    fireEvent.click(screen.getByTestId("mcp-analytics-range-30d"));
    fireEvent.click(screen.getByTestId("mcp-analytics-scope-workspace"));
    await waitFor(() =>
      expect(api.get).toHaveBeenCalledWith(URL, {
        params: { range: "30d", scope: "workspace" },
      }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("mcp-analytics-app-row-slack")).toBeNull(),
    );
    expect(screen.getByTestId("mcp-analytics-app-row-hubspot")).toBeInTheDocument();
    expect(
      screen.getAllByTestId("mcp-analytics-scope-pill-workspace").length,
    ).toBeGreaterThan(0);
  });

  it("falls back to labelled sample data when the endpoint fails", async () => {
    api.get.mockRejectedValue(new Error("404"));
    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);
    expect(
      await screen.findByTestId("mcp-analytics-preview-notice"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("mcp-kpi-spend")).toHaveTextContent("$");
  });
});
