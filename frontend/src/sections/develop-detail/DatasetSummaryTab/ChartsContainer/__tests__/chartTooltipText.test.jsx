import React from "react";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import AreaChart from "../AreaChart";
import ColumnBarChart from "../ColumnBarChart";
import HeatChart from "../HeatChart";
import DonutChart from "../DonutChart";
import RedarChart from "../RedarChart";
import StackBarChart from "../StackBarChart";

const charts = vi.hoisted(() => ({ props: [] }));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));
vi.mock("src/theme/data-colors", () => ({
  chartAxisColors: () => ({
    foreColor: "#111",
    gridColor: "#ddd",
    surface: "#fff",
  }),
}));
vi.mock("src/sections/projects/ChartsView/common", () => ({
  generateAllColors: () => ["#000"],
}));
vi.mock("src/theme/palette", () => ({ palette: {}, green: { 500: "#0a0" } }));
vi.mock("src/components/svg-color/svg-color", () => ({ default: () => null }));
vi.mock("../../CompareDatasetSummaryIcon", () => ({ default: () => null }));
vi.mock("../TotalRowCount", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/DataTab/common", () => ({
  cleanChoiceLabel: (value) => value,
}));

const theme = createTheme({ palette: { mode: "light" } });
const payload = `<img src=x onerror=alert(1)> & '"`;
const escaped = "&lt;img src=x onerror=alert(1)&gt; &amp; &#039;&quot;";

function chartOptions(element) {
  charts.props = [];
  const view = render(<ThemeProvider theme={theme}>{element}</ThemeProvider>);
  const props = charts.props.at(-1);
  view.unmount();
  return props.options;
}

function expectEscapedTooltip(options) {
  expect(options.tooltip.theme).toBe("light");
  expect(options.tooltip.x.formatter(payload)).toBe(escaped);
  expect(options.tooltip.y.title.formatter(payload)).toBe(`${escaped}: `);
  expect(options.tooltip.y).not.toHaveProperty("formatter");
}

describe("Dataset summary chart tooltip text", () => {
  it("escapes column chart labels and keeps the chart values", () => {
    const options = chartOptions(
      <ColumnBarChart
        data={[{ name: payload, value: [4, 8] }]}
        graphLabels={["A", "B"]}
      />,
    );
    expectEscapedTooltip(options);
  });

  it("escapes stacked bar categories", () => {
    const options = chartOptions(
      <StackBarChart
        data={[{ name: "Eval", value: [1, 2, 3, 4], total_cells: 10 }]}
        graphLabels={[payload]}
        headerData={{ average: 50, totalCells: 10 }}
      />,
    );
    expectEscapedTooltip(options);
  });

  it("escapes area chart labels without treating the index as the label", () => {
    const options = chartOptions(
      <AreaChart
        data={[{ name: payload, value: [4, 8] }]}
        graphLabels={[payload, "B"]}
      />,
    );
    expect(options.tooltip.theme).toBe("light");
    expect(options.tooltip.x.formatter(1, { dataPointIndex: 0 })).toBe(escaped);
    expect(options.tooltip.y.title.formatter(payload)).toBe(`${escaped}: `);
    expect(options.tooltip.y).not.toHaveProperty("formatter");
  });

  it("escapes radar chart labels", () => {
    const options = chartOptions(
      <RedarChart
        data={[{ name: "Series", value: [4, 8] }]}
        graphLabels={[payload, "Safe"]}
      />,
    );
    expectEscapedTooltip(options);
  });

  it("escapes heatmap labels", () => {
    const options = chartOptions(
      <HeatChart
        data={[{ name: "Series", value: [4, 8] }]}
        graphLabels={[payload, "Safe"]}
      />,
    );
    expectEscapedTooltip(options);
  });

  it("escapes donut tooltip titles", () => {
    const options = chartOptions(
      <DonutChart
        data={[{ name: payload, value: [42], total_cells: 1 }]}
        graphLabels={[payload]}
        headerData={{ average: {} }}
      />,
    );
    expect(options.tooltip.theme).toBe("light");
    expect(options.tooltip.y.title.formatter(payload)).toBe(`${escaped}: `);
    expect(options.tooltip.y).not.toHaveProperty("formatter");
  });

  it("preserves donut caller tooltip options while escaping the title", () => {
    const custom = vi.fn(() => "custom tooltip");
    const options = chartOptions(
      <DonutChart
        data={[{ name: payload, value: [42], total_cells: 1 }]}
        graphLabels={[payload]}
        headerData={{ average: {} }}
        options={{ tooltip: { enabled: true, custom } }}
      />,
    );
    expect(options.tooltip.enabled).toBe(true);
    expect(options.tooltip.custom).toBe(custom);
    expect(options.tooltip.y.title.formatter(payload)).toBe(`${escaped}: `);
  });
});
