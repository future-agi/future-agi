import { describe, expect, it } from "vitest";

import {
  escapedLegendFormatter,
  escapedTooltip,
} from "src/components/charts/chartTextOptions";

describe("Gateway chart text formatters", () => {
  it.each([
    ["<img src=x onerror=alert(1)>", "&lt;img src=x onerror=alert(1)&gt;"],
    ["&'<>\"", "&amp;&#039;&lt;&gt;&quot;"],
  ])("escapes %s in legend and tooltip text", (payload, escaped) => {
    expect(escapedLegendFormatter(payload)).toBe(escaped);
    expect(escapedTooltip.x.formatter(payload)).toBe(escaped);
    expect(escapedTooltip.y.title.formatter(payload)).toBe(`${escaped}: `);
  });
});
