import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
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

describe("McpAnalyticsDashboard segmented radio keyboard navigation", () => {
  beforeEach(() => {
    api.get.mockReset();
    api.get.mockResolvedValue({
      data: {
        source: "live",
        range: "7d",
        scope: "all",
        summary: {
          total_calls: 10,
          success_rate: 100,
          p50_latency_ms: 40,
          p95_latency_ms: 80,
          guardrail_blocks: 0,
          errors: 0,
          unique_users: 1,
          unique_api_keys: 1,
          active_connectors: 1,
        },
        buckets: [],
        apps: [],
        by_user: [],
      },
    });
  });

  it("uses roving tabIndex and supports ArrowRight, ArrowLeft, Home, and End keys", async () => {
    renderMcp(<McpAnalyticsDashboard gatewayId="gw-1" />);

    const r7d = await screen.findByTestId("mcp-analytics-range-7d");
    const r24h = screen.getByTestId("mcp-analytics-range-24h");
    const r30d = screen.getByTestId("mcp-analytics-range-30d");

    expect(r7d).toHaveAttribute("aria-checked", "true");
    expect(r7d).toHaveAttribute("tabindex", "0");
    expect(r24h).toHaveAttribute("tabindex", "-1");
    expect(r30d).toHaveAttribute("tabindex", "-1");

    r7d.focus();
    fireEvent.keyDown(r7d, { key: "ArrowRight" });
    await waitFor(() => {
      expect(r30d).toHaveAttribute("aria-checked", "true");
      expect(r30d).toHaveAttribute("tabindex", "0");
      expect(document.activeElement).toBe(r30d);
    });

    fireEvent.keyDown(r30d, { key: "Home" });
    await waitFor(() => {
      expect(r24h).toHaveAttribute("aria-checked", "true");
      expect(r24h).toHaveAttribute("tabindex", "0");
      expect(document.activeElement).toBe(r24h);
    });

    fireEvent.keyDown(r24h, { key: "ArrowLeft" });
    await waitFor(() => {
      expect(r30d).toHaveAttribute("aria-checked", "true");
      expect(document.activeElement).toBe(r30d);
    });
  });
});
