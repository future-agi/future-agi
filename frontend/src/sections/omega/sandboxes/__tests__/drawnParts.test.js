import { describe, expect, it } from "vitest";

import { MOST_PARTS, drawnParts } from "../lib/drawnParts";

const svg = (inside) =>
  `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">${inside}</svg>`;
const parts = (inside) => drawnParts(svg(inside));

describe("drawnParts", () => {
  it("counts the parts of a drawing", () => {
    expect(parts("<g><rect/><rect/></g><!-- a note -->")).toBe(4);
  });

  it("counts a part each time it is drawn, whatever its name", () => {
    const dot = '<defs><g id="dot, 1;(a)"><path/><path/></g></defs>';
    expect(parts(dot)).toBe(5);
    expect(
      parts(
        `${dot}<use href="#dot, 1;(a)"/>`.replaceAll("dot, 1;(a)", "dot,1;(a)"),
      ),
    ).toBe(9);
    expect(
      parts('<path id="m,1"/><use href="#m,1"/><use xlink:href="#m,1"/><use/>'),
    ).toBe(7);
  });

  it("counts a fill for every shape it is used for", () => {
    const fill =
      '<linearGradient id="f"><stop/><stop/><stop/></linearGradient>';
    const shapes = "<rect/>".repeat(10);
    const plain = parts(`${fill}<g>${shapes}</g>`);
    for (const filled of [
      `<g fill="url(#f)">${shapes}</g>`,
      `<g style="fill: url(&quot;#f&quot;)">${shapes}</g>`,
      `<style>rect{fill:url(#f)}</style><g>${shapes}</g>`,
    ])
      expect(parts(fill + filled)).toBeGreaterThanOrEqual(plain + 40);
  });

  it("counts the hatches of a chart, which are small tiles", () => {
    const chart = (tile, bars = "<g>", root = 'viewBox="0 0 460 345"') =>
      drawnParts(
        svg(
          `<pattern id="h" patternUnits="userSpaceOnUse" ${tile}><path/></pattern>${bars}<rect fill="url(#h)"/></g>`,
        ).replace("<svg ", `<svg ${root} `),
      );
    const small = 'width="72" height="72"';
    expect(chart(small)).toBeLessThan(40);
    expect(
      chart(small, '<g transform="translate(9 9) scale(0.1 -0.1)">'),
    ).toBeLessThan(40);
    expect(chart('width="3000" height="3000"')).toBeNull();
    expect(chart(`${small} patternTransform="scale(9)"`)).toBeNull();
    expect(chart(small, '<g transform="scale(9)">')).toBeNull();
    expect(chart(small, '<g transform="scale (1, 9)">')).toBeNull();
    expect(chart(small, '<g style="transform: scale(9)">')).toBeNull();
    expect(chart(small, "<g>", 'viewBox="0 0 1 1"')).toBeNull();
  });

  it("counts long outlines for more than short ones", () => {
    expect(parts(`<path d="${"M0 0".repeat(100)}"/>`)).toBe(6);
  });

  it("counts fine dashes on a long line, and hardly those of a grid", () => {
    const line = (d, dash) =>
      `<path d="${d}" style="fill: none; stroke: #b0b0b0; stroke-dasharray: ${dash}"/>`;
    expect(parts(line("M 57.6 307.5 L 57.6 41.4", "2.96,1.28"))).toBeLessThan(
      6,
    );
    expect(parts(line("M 57.6 307.5 L 57.6 41.4", "none"))).toBeLessThan(4);
    expect(parts(line("M0 0C90000 0 0 90000 600 400", "0.01"))).toBeGreaterThan(
      MOST_PARTS,
    );
    expect(
      parts(
        '<path id="a" d="M0 0L90000 90000"/><use href="#a" stroke-dasharray=".01"/>',
      ),
    ).toBeGreaterThan(MOST_PARTS);
  });

  it("counts a see-through group inside another for much more", () => {
    const group = (inside) => `<g opacity=".5">${inside}</g>`;
    const dots = '<path style="opacity: 0.3"/>'.repeat(20);
    expect(parts(group(dots))).toBeLessThan(40);
    expect(parts(group(group(dots)))).toBeGreaterThan(100);
    expect(
      parts(`<g id="a" opacity=".5"/>${group('<use href="#a"/>'.repeat(9))}`),
    ).toBeGreaterThan(900);
    expect(parts(`<style>*{opacity:.5}</style>${dots}`)).toBeGreaterThan(2000);
    expect(parts(`<g opacity="1"><g opacity="1.0"/></g>`)).toBe(3);
  });

  it("allows what charts and logos use", () => {
    const chart = `<!-- made by a chart library -->
      <metadata><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"><rdf:li rdf:resource="#none"/></rdf:RDF></metadata>
      <style type="text/css">*{stroke-linejoin: round; stroke-linecap: butt}</style>
      <defs><linearGradient id="a"><stop offset="0" style="stop-color:#fff"/></linearGradient>
        <linearGradient id="sky" xlink:href="#a"/><clipPath id="p1"><rect/></clipPath></defs>
      <g id="data: one" data-note="C:\\all" aria-label="url(#none)" clip-path="url(#p1)">
        <use xlink:href="#m" style="fill: rgb(31, 119, 180); opacity: 0.5"/><path id="m" fill="url('#sky')"/>
        <image xlink:href="data:image/png;base64,AAAA"/><a href="#none"><text font-family="Arial">12</text></a></g>`;
    // A part that is used again has only plain colours.
    expect(parts(chart)).toBeNull();
    expect(parts(chart.replace(`fill="url('#sky')"`, ""))).toBeLessThan(40);
    expect(
      parts(
        '<style>.b{clip-path:url(#clip)}</style><clipPath id="clip"><rect/></clipPath><path class="b"/>',
      ),
    ).toBeLessThan(40);
  });

  it.each([
    ["a part that contains itself", '<g id="a"><use href="#a"/></g>'],
    [
      "a used part that uses another",
      '<path id="a"/><g id="b"><use href="#a"/></g><use href="#b"/>',
    ],
    ["a part that isn't there", '<use href="#a"/>'],
    ["a name written in another way", '<g id="a"/><use href="#%61"/>'],
    [
      "a drawing inside the drawing",
      '<image href="data:image/svg+xml,%3Csvg/%3E"/>',
    ],
    ["a blur", '<filter id="f"/><rect filter="url(#f)"/>'],
    ["a blur in a style", '<rect style="filter:blur(2px)"/>'],
    ["a marker", '<path style="marker-mid:url(#m)"/>'],
    ["an animation", '<rect><set attributeName="x" to="1"/></rect>'],
    [
      "HTML",
      '<foreignObject><p xmlns="http://www.w3.org/1999/xhtml"/></foreignObject>',
    ],
    ["a style sheet with other rules", "<style>@media print{a{x:y}}</style>"],
    ["a style with a value from elsewhere", '<rect style="fill:var(--a)"/>'],
    ["dashes around text", '<g stroke-dasharray="1"><text>a</text></g>'],
    ["dashes for all parts", "<style>path{stroke-dasharray:1}</style>"],
    ["a style with escapes", '<rect style="f\\69ll:red"/>'],
  ])("can't tell for %s", (_, inside) => {
    expect(parts(inside)).toBeNull();
  });

  it("reads long texts quickly", () => {
    const long = "-".repeat(400_000);
    const started = performance.now();
    parts(`<rect class="${long}"/>`);
    parts(`<rect style="${long}"/>`);
    parts(`<rect fill="url(#${long}"/>`);
    parts(`<style>${long}</style>`);
    parts(`<path d="${"1".repeat(400_000)}" stroke-dasharray="1"/>`);
    expect(performance.now() - started).toBeLessThan(20_000);
  }, 60_000);

  it("refuses text that is no SVG", () => {
    expect(() => drawnParts("<svg>")).toThrow("can't be read");
  });
});
