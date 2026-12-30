/* eslint-disable react/prop-types */
import React from "react";
import ExperimentEvaluationChart from "../ExperimentEvaluationChart";
import { describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";

const { mockChart } = vi.hoisted(() => ({ mockChart: vi.fn(() => null) }));

vi.mock("@mui/material", () => ({
  Box: ({ children }) => <div>{children}</div>,
  Typography: ({ children }) => <span>{children}</span>,
  useTheme: () => ({ palette: { mode: "light" } }),
}));

vi.mock("react-apexcharts", () => ({ default: mockChart }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/theme/data-colors", () => ({
  chartAxisColors: () => ({ foreColor: "#000", gridColor: "#fff" }),
}));
vi.mock("src/utils/utils", () => ({
  getUniqueColorPalette: () => ({ solid: "#000", tagForeground: "#fff" }),
}));

describe("ExperimentEvaluationChart tooltip text", () => {
  it("escapes tooltip labels while preserving axis labels and scores", () => {
    const label = `<img src="x" onerror='a&b'>`;

    render(
      <ExperimentEvaluationChart
        col={{ name: "score-1" }}
        rows={[{ experiment_dataset_name: label, "score-1": 42 }]}
      />,
    );

    const props = mockChart.mock.calls.at(-1)[0];
    expect(props.options.tooltip.x.formatter(label)).toBe(
      "&lt;img src=&quot;x&quot; onerror=&#039;a&amp;b&#039;&gt;",
    );
    expect(props.options.tooltip.y.title.formatter(label)).toBe(
      "&lt;img src=&quot;x&quot; onerror=&#039;a&amp;b&#039;&gt;: ",
    );
    expect(props.series[0].data[0].x).toBe(label);
    expect(props.series[0].data[0].y).toBe(42);
  });

  it("keeps ordinary tooltip labels and numeric values unchanged", () => {
    render(
      <ExperimentEvaluationChart
        col={{ name: "score-1" }}
        rows={[{ experiment_dataset_name: "Run 1", "score-1": 87.5 }]}
      />,
    );

    const props = mockChart.mock.calls.at(-1)[0];
    expect(props.options.tooltip.x.formatter("Run 1")).toBe("Run 1");
    expect(props.options.tooltip.y.title.formatter("Score")).toBe("Score: ");
    expect(props.series[0].data[0].y).toBe(87.5);
  });
});
