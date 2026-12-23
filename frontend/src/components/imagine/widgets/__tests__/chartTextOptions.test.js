import { describe, expect, it } from "vitest";
import {
  chartText,
  escapedLegendFormatter,
  escapedTooltip,
  numericSeries,
  xySeries,
} from "../chartTextOptions";

describe("chartTextOptions", () => {
  it("formats strings, arrays, and numbers as escaped plain text", () => {
    expect(chartText("<img src=x onerror=alert(1)>")).toBe(
      "&lt;img src=x onerror=alert(1)&gt;",
    );
    expect(chartText(["<b>", "x"])).toBe("&lt;b&gt; x");
    expect(chartText(3)).toBe("3");
    expect(chartText(null)).toBe("");
    expect(escapedLegendFormatter("<svg>")).toBe("&lt;svg&gt;");
    expect(escapedTooltip.y.title.formatter("<b>series</b>")).toBe(
      "&lt;b&gt;series&lt;/b&gt;: ",
    );
    expect(escapedTooltip.y.title.formatter("")).toBe("");
  });

  it("coerces non-axis pie and donut series entries to finite numbers", () => {
    expect(
      numericSeries([1, "2", "<img src=x onerror=alert(1)>", null, Infinity]),
    ).toEqual([1, 2, 0, 0, 0]);
    expect(numericSeries(null)).toEqual([]);
  });

  it("strips extra per-point fields from axis chart series", () => {
    const input = [
      {
        name: "a",
        data: [
          {
            x: "a",
            y: 1,
            z: "<img>",
            goals: [{ name: "<img>", value: 2, strokeColor: "red" }],
          },
          ["b", 2, "<img>"],
          5,
        ],
      },
    ];
    expect(xySeries(input)).toEqual([
      {
        name: "a",
        data: [{ x: "a", y: 1 }, ["b", 2], 5],
      },
    ]);
  });
});
