import { describe, expect, it } from "vitest";
import { treePaneHeight } from "../leftPanelSplit";

const HEADER = 40;
const ROW = 40;
const tree = (rows, rowHeight = ROW) => ({
  rowBottoms: Array.from(
    { length: rows },
    (_, i) => HEADER + (i + 1) * rowHeight,
  ),
  contentHeight: HEADER + rows * rowHeight,
});

describe("tree pane height beside a panning agent graph", () => {
  it("shows all five rows of a Gemini trace above a graph that pans", () => {
    expect(
      treePaneHeight({ panelHeight: 700, graphNeed: Infinity, ...tree(5) }),
    ).toBe(HEADER + 5 * ROW);
  });

  it("caps a long tree at about 45% of the panel, at a row's edge", () => {
    const height = treePaneHeight({ panelHeight: 700, ...tree(30, 36) });
    expect(height).toBeLessThanOrEqual(700 * 0.45);
    expect(height).toBeGreaterThan(700 * 0.45 - 36);
    expect((height - HEADER) % 36).toBe(0);
  });

  it("is unknown until the tree has been measured", () => {
    expect(
      treePaneHeight({ panelHeight: 700, ...tree(0), contentHeight: 0 }),
    ).toBeNull();
  });
});

describe("tree pane height beside a graph that shows whole", () => {
  it("sizes a two-row tree to its rows and gives the graph the rest", () => {
    const height = treePaneHeight({
      panelHeight: 900,
      graphNeed: 353,
      ...tree(2),
    });
    expect(height).toBe(HEADER + 2 * ROW);
  });

  it("sizes a two-row tree to its rows before the graph reports its size", () => {
    const height = treePaneHeight({
      panelHeight: 900,
      graphNeed: null,
      ...tree(2),
    });
    expect(height).toBe(HEADER + 2 * ROW);
  });

  it("lets a long tree use what a small graph leaves, at a row's edge", () => {
    const height = treePaneHeight({
      panelHeight: 900,
      graphNeed: 353,
      ...tree(30),
    });
    expect(height).toBe(HEADER + 12 * ROW);
  });

  it("keeps up to eight rows whole beside a graph that wants more room", () => {
    const height = treePaneHeight({
      panelHeight: 1000,
      graphNeed: 900,
      ...tree(30),
    });
    expect(height).toBe(HEADER + 8 * ROW);
  });

  it("still caps the kept rows at about 45% of a short panel", () => {
    const height = treePaneHeight({
      panelHeight: 600,
      graphNeed: 500,
      ...tree(30),
    });
    expect(height).toBe(HEADER + 5 * ROW);
  });

  it("leaves a usable graph pane even when the graph is tiny", () => {
    const height = treePaneHeight({
      panelHeight: 700,
      graphNeed: 100,
      graphMinHeight: 240,
      ...tree(30),
    });
    expect(height).toBe(HEADER + 10 * ROW);
  });
});
