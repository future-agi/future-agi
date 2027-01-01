import React from "react";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import DeterministicEvaluationChart from "../DeterministicEvaluationChart";

const charts = vi.hoisted(() => ({ props: [] }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid="deterministic-chart" />;
  },
}));
vi.mock("src/theme/data-colors", () => ({
  chartAxisColors: () => ({ foreColor: "#111", gridColor: "#ddd" }),
}));
vi.mock("src/utils/utils", () => ({
  formatPercentage: (value) => `${value}%`,
}));
vi.mock("../common", () => ({ getLabel: (value) => value }));

const theme = createTheme({ palette: { mode: "light" } });
const payload = `<img src=x onerror=alert(1)> & '"`;
const escaped = "&lt;img src=x onerror=alert(1)&gt; &amp; &#039;&quot;";

describe("Deterministic evaluation chart tooltip text", () => {
  it("escapes donut labels and preserves percentage values", () => {
    charts.props = [];
    render(
      <ThemeProvider theme={theme}>
        <DeterministicEvaluationChart
          title="Choice evaluation"
          data={[{ name: payload, value: 42, color: "#000" }]}
        />
      </ThemeProvider>,
    );

    const props = charts.props.at(-1);
    expect(props.options.labels).toEqual([payload]);
    expect(props.options.tooltip.theme).toBe("light");
    expect(props.options.tooltip.y.title.formatter(payload)).toBe(
      `${escaped}: `,
    );
    expect(props.options.tooltip.y.formatter(42)).toBe("42%");
  });

  it("keeps ordinary donut labels unchanged", () => {
    charts.props = [];
    render(
      <ThemeProvider theme={theme}>
        <DeterministicEvaluationChart
          title="Choice evaluation"
          data={[{ name: "Pass", value: 100, color: "#000" }]}
        />
      </ThemeProvider>,
    );

    const props = charts.props.at(-1);
    expect(props.options.tooltip.y.title.formatter("Pass")).toBe("Pass: ");
    expect(props.options.tooltip.y.formatter(100)).toBe("100%");
  });
});
