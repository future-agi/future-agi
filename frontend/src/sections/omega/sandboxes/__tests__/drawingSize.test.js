import { describe, expect, it } from "vitest";

import { canBeDrawn, partsOf } from "../lib/drawingSize";

const svg = (inside) =>
  `<?xml version="1.0"?><!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd"><svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">${inside}</svg>`;
const DOT =
  '<defs><path id="dot" d="M0 3"/><clipPath id="c"><rect/></clipPath></defs>';
const pngOf = (width, height) =>
  btoa(
    `\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR${[width, height]
      .flatMap((side) => [side >> 24, side >> 16, side >> 8, side])
      .map((byte) => String.fromCharCode(byte & 255))
      .join("")}\x08\x06\x00\x00\x00`,
  );

describe("how much there is to draw", () => {
  it("counts a part again wherever it is used", () => {
    expect(partsOf(svg("<g><rect/><rect/></g>"))).toBe(4);
    // svg, defs, path, and 4 for the clip; then each dot with its path and clip.
    expect(
      partsOf(
        svg(
          DOT +
            '<use xlink:href="#dot" clip-path="url(#c)"/><use href="#dot" style="clip-path: url(&quot;#c&quot;)"/>',
        ),
      ),
    ).toBe(19);
  });

  it("counts a long path and a picture by their size", () => {
    expect(partsOf(svg(`<path d="${"M0 1".repeat(1000)}"/>`))).toBe(42);
    const image = (width, height) =>
      svg(
        `<image xlink:href="data:image/png;base64,\n${pngOf(width, height)}"/>`,
      );
    expect(partsOf(image(2000, 1000))).toBe(2002);
    expect(canBeDrawn(image(30_000, 30_000))).toBe(false);
  });

  it.each([
    [
      "a chart with 12,000 dots",
      DOT + '<use xlink:href="#dot" x="1" clip-path="url(#c)"/>'.repeat(12_000),
      true,
    ],
    ["the style of a chart", "<style>*{stroke-linejoin: round}</style>", true],
    [
      "a link to a picture elsewhere",
      '<image href="https://example.com/a.png"/>',
      true,
    ],
    ["very many parts", "<g/>".repeat(100_001), false],
    [
      "parts that name each other",
      `<g id="a0"/>${Array.from({ length: 20 }, (_, n) => `<g id="a${n + 1}"><use href="#a${n}"/><use href="#a${n}"/></g>`).join("")}`,
      false,
    ],
    [
      "clips that name each other",
      `<clipPath id="a0"/>${Array.from({ length: 20 }, (_, n) => `<clipPath id="a${n + 1}"><rect clip-path="url(#a${n})"/><rect style="clip-path:URL( '#a${n}' )"/></clipPath>`).join("")}`,
      false,
    ],
    [
      "many parts behind a mask",
      `<mask id="m"/>${'<rect mask="url(#m)"/>'.repeat(3000)}`,
      false,
    ],
    ["a part that contains itself", '<g id="a"><use href="#a"/></g>', false],
    ["very deep parts", "<g>".repeat(300) + "</g>".repeat(300), false],
    ["a filter", '<filter id="f"/>', false],
    ["a style that refers to a part", "<style>*{mask: url(#m)}</style>", false],
    [
      "a drawing inside the drawing",
      '<image href="data:image/svg+xml,x"/>',
      false,
    ],
    ["text that is no drawing", "<g>", false],
  ])("%s", (_, inside, says) => {
    expect(canBeDrawn(svg(inside))).toBe(says);
  });

  it("doesn't count what declares its own parts, or is very long", () => {
    expect(canBeDrawn(`<!DOCTYPE svg [<!ENTITY a "b">]>${svg("")}`)).toBe(
      false,
    );
    expect(canBeDrawn(svg(" ".repeat(5_000_001)))).toBe(false);
  });

  it("is quick for odd text", () => {
    const started = performance.now();
    for (const odd of ["url(", "url(#", " ", "\\"])
      partsOf(svg(`<g style="${odd.repeat(200_000)}"/>`));
    expect(performance.now() - started).toBeLessThan(2000);
  });
});
