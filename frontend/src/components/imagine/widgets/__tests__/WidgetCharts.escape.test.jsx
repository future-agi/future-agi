import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import WidgetPieChart from "../WidgetPieChart";
import WidgetDonutChart from "../WidgetDonutChart";
import WidgetBarChart from "../WidgetBarChart";
import WidgetLineChart from "../WidgetLineChart";
import WidgetAreaChart from "../WidgetAreaChart";
import WidgetRadarChart from "../WidgetRadarChart";
import WidgetHeatmap from "../WidgetHeatmap";

const captured = vi.hoisted(() => []);

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    captured.push(props);
    return null;
  },
}));

const TAG_LABEL = `<b data-x="1">label & 'view'</b>`;

describe("Imagine chart widgets plain-text legend and tooltip formatting", () => {
  beforeEach(() => {
    captured.length = 0;
  });

  it("escapes legend/tooltip labels and normalizes series in pie and donut charts", () => {
    for (const Component of [WidgetPieChart, WidgetDonutChart]) {
      captured.length = 0;
      render(
        <Component
          config={{
            labels: [TAG_LABEL],
            series: [TAG_LABEL, "4"],
          }}
        />,
      );
      expect(captured).toHaveLength(1);
      const { options, series } = captured[0];
      expect(options.labels).toEqual([TAG_LABEL]);
      expect(options.legend.formatter(TAG_LABEL)).not.toContain("<");
      expect(options.tooltip.x.formatter(TAG_LABEL)).not.toContain("<");
      expect(options.tooltip.y.formatter(TAG_LABEL)).not.toContain("<");
      expect(options.tooltip.y.title.formatter(TAG_LABEL)).not.toContain("<");
      expect(series).toEqual([0, 4]);
    }
  });

  it("escapes legend/tooltip labels and strips z/goals in bar, line, area, and radar charts", () => {
    for (const Component of [
      WidgetBarChart,
      WidgetLineChart,
      WidgetAreaChart,
      WidgetRadarChart,
    ]) {
      captured.length = 0;
      render(
        <Component
          config={{
            categories: [TAG_LABEL],
            series: [
              {
                name: TAG_LABEL,
                data: [
                  {
                    x: "a",
                    y: 1,
                    z: TAG_LABEL,
                    goals: [
                      {
                        name: TAG_LABEL,
                        value: 2,
                        strokeColor: "red",
                      },
                    ],
                  },
                ],
              },
            ],
          }}
        />,
      );
      expect(captured).toHaveLength(1);
      const { options, series } = captured[0];
      expect(options.xaxis.categories).toEqual([TAG_LABEL]);
      expect(options.legend.formatter(TAG_LABEL)).not.toContain("<");
      expect(options.tooltip.x.formatter(TAG_LABEL)).not.toContain("<");
      expect(options.tooltip.y.formatter(TAG_LABEL)).not.toContain("<");
      expect(options.tooltip.y.title.formatter(TAG_LABEL)).not.toContain("<");
      expect(series[0].data).toEqual([{ x: "a", y: 1 }]);
    }
  });

  it("escapes heatmap legend/tooltip text and strips z from heatmap points", () => {
    render(
      <WidgetHeatmap
        config={{
          categories: [TAG_LABEL],
          ranges: [{ from: 0, to: 1, name: TAG_LABEL }],
          series: [
            {
              name: TAG_LABEL,
              data: [{ x: "a", y: 1, z: TAG_LABEL }],
            },
          ],
        }}
      />,
    );
    expect(captured).toHaveLength(1);
    const { options, series } = captured[0];
    expect(options.legend.formatter(TAG_LABEL)).not.toContain("<");
    expect(options.tooltip.x.formatter(TAG_LABEL)).not.toContain("<");
    expect(options.tooltip.y.formatter(TAG_LABEL)).not.toContain("<");
    expect(options.tooltip.y.title.formatter(TAG_LABEL)).not.toContain("<");
    expect(series[0].data).toEqual([{ x: "a", y: 1 }]);
  });
});
