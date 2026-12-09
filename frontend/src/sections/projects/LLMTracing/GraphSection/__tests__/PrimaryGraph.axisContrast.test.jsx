import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { palette } from "src/theme/palette";
import PrimaryGraph from "../PrimaryGraph";

const chartProps = vi.hoisted(() => ({ current: null }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    chartProps.current = props;
    return <div data-testid="apex-chart" />;
  },
}));

vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));

vi.mock("src/hooks/useDashboards", () => ({
  PROPERTY_CATALOG_REQUEST_TIMEOUT_MS: 9_000,
  isPropertyCatalogNotReadyError: (error) =>
    error?.response?.status === 503 &&
    error?.response?.data?.code === "property_catalog_not_ready",
  usePropertyCatalog: () => ({
    error: {
      response: { status: 503, data: { code: "property_catalog_not_ready" } },
    },
    legacyFallbackRequired: true,
    metrics: [],
  }),
}));

vi.mock("../../common", () => ({
  toBackendFilters: (filters) =>
    filters.map(({ id: _id, ...filter }) => filter),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    dashboard: { metrics: "/dashboard/metrics/" },
    project: {
      getTraceGraphData: () => "/tracer/trace/get_graph_methods/",
      getSpanGraphData: () => "/tracer/observation-span/get_graph_methods/",
    },
  },
}));

const themeFor = (mode) => createTheme({ palette: palette(mode) });

// Relative luminance and contrast ratio per WCAG 2.x.
const toRgb = (color) => {
  const hex = color.trim().match(/^#([0-9a-f]{6})$/i);
  if (hex) {
    return [0, 2, 4].map((i) => parseInt(hex[1].slice(i, i + 2), 16));
  }
  const rgb = color.match(/rgba?\(([^)]+)\)/);
  if (rgb)
    return rgb[1]
      .split(",")
      .slice(0, 3)
      .map((v) => Number(v));
  throw new Error(`Unparsed colour ${color}`);
};
const luminance = (color) => {
  const [r, g, b] = toRgb(color).map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (a, b) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

const renderGraph = (theme) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <PrimaryGraph observeIdOverride="project-override" />
    </QueryClientProvider>,
    { theme },
  );
};

describe("Traces graph axis labels are readable", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    chartProps.current = null;
    axios.get.mockResolvedValue({
      data: {
        result: {
          metrics: [
            {
              category: "system_metric",
              name: "latency",
              displayName: "Latency",
              type: "number",
            },
          ],
        },
      },
    });
    axios.post.mockResolvedValue({
      data: {
        result: {
          metric_name: "latency",
          query_complete: true,
          query_status: "complete",
          query_sampled: false,
          data: [
            {
              timestamp: "2026-10-20T12:00:00Z",
              value: 120,
              primary_traffic: 3,
            },
          ],
        },
      },
    });
  });

  it.each(["light", "dark"])(
    "draws every axis label in text.secondary at 11px or more with 3:1 contrast in %s mode",
    async (mode) => {
      const theme = themeFor(mode);
      renderGraph(theme);
      await screen.findByTestId("apex-chart");
      const { options } = chartProps.current;
      const styles = [
        options.xaxis.labels.style,
        ...options.yaxis.map((axis) => axis.labels.style),
      ];
      expect(styles).toHaveLength(3);
      const { paper, default: page } = theme.palette.background;
      styles.forEach((style) => {
        expect(style.colors).toBe(theme.palette.text.secondary);
        expect(contrast(style.colors, paper)).toBeGreaterThanOrEqual(3);
        expect(contrast(style.colors, page)).toBeGreaterThanOrEqual(3);
        expect(parseFloat(style.fontSize)).toBeGreaterThanOrEqual(11);
      });
    },
  );
});
