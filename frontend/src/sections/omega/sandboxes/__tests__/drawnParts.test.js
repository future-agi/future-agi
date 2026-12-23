import { describe, expect, it } from "vitest";

import { drawnParts } from "../lib/drawnParts";

const svg = (inside) =>
  `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">${inside}</svg>`;

describe("drawnParts", () => {
  it("counts the parts of a drawing", () => {
    expect(drawnParts(svg("<g><rect/><rect/></g><!-- a note -->"))).toBe(4);
  });

  it("counts a marker each time it is drawn", () => {
    const marker = '<defs><g id="dot"><path/><path/></g></defs>';
    expect(drawnParts(svg(marker))).toBe(5);
    expect(
      drawnParts(
        svg(`${marker}<use href="#dot"/><use xlink:href="#dot"/><use/>`),
      ),
    ).toBe(14);
  });

  it("counts a fill for every shape it is used for", () => {
    const fill = '<pattern id="lines"><path/></pattern>';
    expect(
      drawnParts(svg(`${fill}<g fill="url(#lines)"><rect/><rect/></g>`)),
    ).toBe(12);
    expect(
      drawnParts(svg(`${fill}<g style="fill: url(&quot;#lines&quot;)"/>`)),
    ).toBe(6);
  });

  it("counts a blur as many shapes, since it takes that long", () => {
    const blur = '<filter id="blur"><feGaussianBlur/></filter>';
    expect(drawnParts(svg(`${blur}<rect filter="url(#blur)"/>`))).toBe(106);
  });

  it("counts long outlines for more than short ones", () => {
    expect(drawnParts(svg(`<path d="${"M0 0".repeat(100)}"/>`))).toBe(6);
  });

  it("leaves out what is not drawn", () => {
    expect(
      drawnParts(
        svg(
          '<g id="all" aria-label="C:\\all #all"><a href="#all"><rect/></a></g>',
        ),
      ),
    ).toBe(4);
  });

  it("allows what charts use: styles, gradients, clips and pictures", () => {
    const chart = svg(
      `<style>*{stroke-linejoin:round} .bar{fill:url(#sky)}</style>
       <defs><linearGradient id="sky"><stop/></linearGradient><clipPath id="p1"><rect/></clipPath></defs>
       <g clip-path="url(#p1)"><rect class="bar"/><image xlink:href="data:image/png;base64,AAAA"/></g>`,
    );
    expect(drawnParts(chart)).toBeLessThan(20);
  });

  it.each([
    ["a part that contains itself", '<g id="a"><use href="#a"/></g>'],
    [
      "a drawing inside the drawing",
      '<image href="data:image/svg+xml,%3Csvg/%3E"/>',
    ],
    [
      "a style sheet that uses other parts",
      '<pattern id="p"/><style>rect{fill:url(#p)}</style>',
    ],
    [
      "an animation that changes what is used",
      '<rect id="r"/><use><set attributeName="href" to="#r"/></use>',
    ],
  ])("can't tell for %s", (_, inside) => {
    expect(drawnParts(svg(inside))).toBe(Infinity);
  });

  it("refuses text that is no SVG", () => {
    expect(() => drawnParts("<svg>")).toThrow("can't be read");
  });
});
