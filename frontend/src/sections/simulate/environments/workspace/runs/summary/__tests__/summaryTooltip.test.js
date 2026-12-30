import { describe, it, expect } from "vitest";
import { summaryTooltip } from "../summaryTooltip";

const MARKUP = `<img src=x onerror="a('b')"> & more`;
const ESCAPED =
  "&lt;img src=x onerror=&quot;a(&#039;b&#039;)&quot;&gt; &amp; more";

describe("summaryTooltip", () => {
  const { x, y } = summaryTooltip(["Run 1", MARKUP]);

  it("escapes an eval name that holds markup", () => {
    expect(y.title.formatter(MARKUP)).toBe(`${ESCAPED}: `);
  });

  it("keeps an ordinary eval name as written, and an empty one empty", () => {
    expect(y.title.formatter("Task success")).toBe("Task success: ");
    expect(y.title.formatter("")).toBe("");
  });

  it("shows the run's label when a line chart passes its position", () => {
    expect(x.formatter(1, { dataPointIndex: 0 })).toBe("Run 1");
    expect(x.formatter(2, { dataPointIndex: 1 })).toBe(ESCAPED);
  });

  it("shows the run's label when a column chart passes the label", () => {
    expect(x.formatter("Run 1", { dataPointIndex: 0 })).toBe("Run 1");
    expect(x.formatter(MARKUP, { dataPointIndex: 1 })).toBe(ESCAPED);
  });

  it("falls back to the given value, escaped, when no run matches", () => {
    expect(x.formatter(MARKUP, { dataPointIndex: 9 })).toBe(ESCAPED);
    expect(x.formatter(MARKUP)).toBe(ESCAPED);
    expect(x.formatter(undefined)).toBe("");
  });

  it("formats scores as percentages, with a dash for no score", () => {
    expect(y.formatter(80)).toBe("80%");
    expect(y.formatter(0)).toBe("0%");
    expect(y.formatter(null)).toBe("-");
  });

  it("escapes a score that arrives as text", () => {
    expect(y.formatter(MARKUP)).toBe(`${ESCAPED}%`);
  });
});
