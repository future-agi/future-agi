import { describe, expect, it } from "vitest";
import {
  chartText,
  escapedLegendFormatter,
  escapedTooltip,
  numericSeries,
  xySeries,
} from "../chartTextOptions";

const HTML_TEXT = `<b data-x="1">label & 'view'</b>`;

describe("chartTextOptions", () => {
  it("formats strings, arrays, and numbers as escaped plain text", () => {
    expect(chartText(HTML_TEXT)).toBe(
      "&lt;b data-x=&quot;1&quot;&gt;label &amp; &#039;view&#039;&lt;/b&gt;",
    );
    expect(chartText(["<b>", "x"])).toBe("&lt;b&gt; x");
    expect(chartText(3)).toBe("3");
    expect(chartText(null)).toBe("");
    expect(escapedLegendFormatter("<span>item</span>")).toBe(
      "&lt;span&gt;item&lt;/span&gt;",
    );
    expect(escapedTooltip.y.formatter(HTML_TEXT)).toBe(
      "&lt;b data-x=&quot;1&quot;&gt;label &amp; &#039;view&#039;&lt;/b&gt;",
    );
    expect(escapedTooltip.y.title.formatter("<b>series</b>")).toBe(
      "&lt;b&gt;series&lt;/b&gt;: ",
    );
    expect(escapedTooltip.y.title.formatter("")).toBe("");
  });

  it("names the category in line and area tooltips, not its position", () => {
    const at = (categoryLabels) => ({
      dataPointIndex: 1,
      w: { globals: { categoryLabels } },
    });
    expect(escapedTooltip.x.formatter(2, at(["a", "<b>"]))).toBe("&lt;b&gt;");
    expect(escapedTooltip.x.formatter("c", at([]))).toBe("c");
  });

  it("coerces non-axis pie and donut series entries to finite numbers", () => {
    expect(numericSeries([1, "2", HTML_TEXT, null, Infinity])).toEqual([
      1, 2, 0, 0, 0,
    ]);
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
            z: "<b>extra</b>",
            goals: [{ name: "<b>goal</b>", value: 2, strokeColor: "red" }],
          },
          ["b", 2, "<b>extra</b>"],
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
