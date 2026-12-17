import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import McpAnalyticsKpiStrip from "./McpAnalyticsKpiStrip";

describe("McpAnalyticsKpiStrip", () => {
  it("renders all 6 KPI metrics inside the shared MetricStrip definition list", () => {
    const theme = createTheme();
    const { container } = render(
      <ThemeProvider theme={theme}>
        <McpAnalyticsKpiStrip
          summary={{
            total_calls: 1250,
            success_rate: 98.4,
            errors: 20,
            p50_latency_ms: 42.3,
            p95_latency_ms: 199.7,
            guardrail_blocks: 3,
            unique_users: 7,
            unique_api_keys: 4,
            active_connectors: 1,
          }}
        />
      </ThemeProvider>,
    );

    const strip = screen.getByTestId("mcp-analytics-kpi-strip");
    expect(strip.querySelector("dl")).toBeInTheDocument();
    expect(container.querySelectorAll("dt")).toHaveLength(6);

    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent(
      /1\.3K|1,250/,
    );
    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent(
      "1 active connector",
    );
    expect(screen.getByTestId("mcp-kpi-success-rate")).toHaveTextContent(
      "98.4%",
    );
    expect(screen.getByTestId("mcp-kpi-latency")).toHaveTextContent("42 ms");
    expect(screen.getByTestId("mcp-kpi-p95-latency")).toHaveTextContent(
      "200 ms",
    );
    expect(screen.getByTestId("mcp-kpi-guardrails")).toHaveTextContent("3");
    expect(screen.getByTestId("mcp-kpi-actors")).toHaveTextContent(
      "7 users · 4 keys",
    );
  });

  it("handles missing summary safely with zero fallbacks", () => {
    const theme = createTheme();
    render(
      <ThemeProvider theme={theme}>
        <McpAnalyticsKpiStrip />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent("0");
    expect(screen.getByTestId("mcp-kpi-total-calls")).toHaveTextContent(
      "0 active connectors",
    );
    expect(screen.getByTestId("mcp-kpi-success-rate")).toHaveTextContent(
      "0.0%",
    );
  });

  it("restores the 1/2/3/6 responsive grid without truncating labels, values, or hints", () => {
    const theme = createTheme();
    render(
      <ThemeProvider theme={theme}>
        <McpAnalyticsKpiStrip
          summary={{
            total_calls: 1250,
            success_rate: 98.4,
            errors: 20,
            p50_latency_ms: 42.3,
            p95_latency_ms: 199.7,
            guardrail_blocks: 3,
            unique_users: 12,
            unique_api_keys: 3,
            active_connectors: 1,
          }}
        />
      </ThemeProvider>,
    );

    const strip = screen.getByTestId("mcp-analytics-kpi-strip");
    const dl = strip.querySelector("dl");
    expect(dl).not.toBeNull();
    const dlClass = Array.from(dl.classList).find((c) => c.startsWith("css-"));
    const cssText = Array.from(document.querySelectorAll("style"))
      .map((node) => node.textContent)
      .join("\n");
    expect(cssText).toMatch(new RegExp(`\\.${dlClass}[^}]*grid-template-columns:\\s*1fr`));
    expect(cssText).toContain("repeat(2, minmax(0, 1fr))");
    expect(cssText).toContain("repeat(3, minmax(0, 1fr))");
    expect(cssText).toContain("repeat(6, minmax(0, 1fr))");

    for (const text of [
      "Unique Users & API Keys",
      "12 users · 3 keys",
      "Median tool execution latency",
      "Attributed callers in window",
    ]) {
      const node = screen.getByText(text);
      const style = window.getComputedStyle(node);
      expect(style.whiteSpace).not.toBe("nowrap");
      expect(style.textOverflow).not.toBe("ellipsis");
    }
  });
});
