import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import WidgetPieCharts from "../WidgetPieCharts";

const h = vi.hoisted(() => ({
  apex: vi.fn(),
}));

vi.mock("react-apexcharts", () => ({
  default: (props) => {
    h.apex(props);
    return <div data-testid={`apex-${props.type}`} />;
  },
}));

vi.mock("../ChartLegend", () => ({
  default: (props) => (
    <div data-testid="chart-legend" data-items={JSON.stringify(props.items)} />
  ),
}));

const makeGroup = (slices, overrides = {}) => ({
  metricIndex: 0,
  metricName: "Trace Count",
  aggregation: "count",
  unit: "",
  hasValues: true,
  slices,
  ...overrides,
});

describe("WidgetPieCharts tooltip formatting", () => {
  beforeEach(() => {
    h.apex.mockClear();
  });

  it("escapes slice labels in tooltip title formatter while keeping raw labels", () => {
    const rawLabel = `<tag attr="v" data='1 & 2'>tier</tag>`;
    render(
      <WidgetPieCharts
        groups={[makeGroup([{ name: rawLabel, value: 12 }])]}
        colorFor={() => "#123456"}
        baseFormatConfig={{}}
        fallbackDecimals={2}
      />,
    );

    expect(h.apex).toHaveBeenCalled();
    const { options } = h.apex.mock.calls[0][0];

    expect(options.labels).toEqual([rawLabel]);

    const formatTitle = options.tooltip?.y?.title?.formatter;
    expect(typeof formatTitle).toBe("function");

    const formatted = formatTitle(rawLabel);
    expect(formatted).toBe(
      "&lt;tag attr=&quot;v&quot; data=&#039;1 &amp; 2&#039;&gt;tier&lt;/tag&gt;: ",
    );
    expect(formatted).not.toContain("<");
    expect(formatTitle("gold")).toBe("gold: ");
    expect(formatTitle(0)).toBe("0: ");
    expect(formatTitle("")).toBe("");
    expect(formatTitle(null)).toBe("");
  });

  it("escapes formatted values including configured unit suffixes", () => {
    const rawUnit = "<span>ms & s</span>";
    render(
      <WidgetPieCharts
        groups={[
          makeGroup([{ name: "gold", value: 5 }], { aggregation: "avg" }),
        ]}
        colorFor={() => "#123456"}
        baseFormatConfig={{ unit: rawUnit }}
        fallbackDecimals={2}
      />,
    );

    expect(h.apex).toHaveBeenCalled();
    const { options } = h.apex.mock.calls[0][0];

    const formatted = options.tooltip.y.formatter(5);
    expect(formatted).not.toContain("<");
    expect(formatted).toContain("&lt;span&gt;ms &amp; s&lt;/span&gt;");
  });

  it("preserves plain numeric values with standard units", () => {
    render(
      <WidgetPieCharts
        groups={[
          makeGroup([{ name: "gold", value: 5 }], {
            aggregation: "avg",
            unit: "ms",
          }),
        ]}
        colorFor={() => "#123456"}
        baseFormatConfig={{}}
        fallbackDecimals={2}
      />,
    );

    expect(h.apex).toHaveBeenCalled();
    const { options } = h.apex.mock.calls[0][0];

    expect(options.tooltip.y.formatter(5)).toBe("5.00 ms");
  });
});
