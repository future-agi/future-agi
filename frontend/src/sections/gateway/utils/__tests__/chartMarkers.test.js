import { describe, expect, it } from "vitest";

import { hasPositivePoint, isolatedPointMarkers } from "../chartMarkers";

const at = (...ys) => ys.map((y, x) => ({ x, y }));
const dots = (series) =>
  isolatedPointMarkers(series, ["red", "blue"], "white").discrete.map(
    ({ seriesIndex, dataPointIndex, fillColor }) => [
      seriesIndex,
      dataPointIndex,
      fillColor,
    ],
  );

describe("isolatedPointMarkers", () => {
  it("dots the only point of a series, a zero included", () => {
    expect(dots([{ data: at(7) }, { data: at(0) }])).toEqual([
      [0, 0, "red"],
      [1, 0, "blue"],
    ]);
  });

  it("dots points with a gap on both sides and leaves joined points alone", () => {
    expect(dots([{ data: at(5, null, 6, null, 1, 2) }])).toEqual([
      [0, 0, "red"],
      [0, 2, "red"],
    ]);
    expect(dots([{ data: at(1, 2, 3) }])).toEqual([]);
  });

  it("reads the bare values of a category axis, and no data at all", () => {
    expect(dots([{ data: [4] }])).toEqual([[0, 0, "red"]]);
    expect(dots([{ data: [4, 5] }, {}])).toEqual([]);
    expect(isolatedPointMarkers(undefined, [], "white")).toEqual({
      size: 0,
      discrete: [],
    });
  });
});

describe("hasPositivePoint", () => {
  it("is false for zero-filled, empty and missing series", () => {
    expect(hasPositivePoint([{ data: at(0, 0) }, { data: [0] }])).toBe(false);
    expect(hasPositivePoint([{ data: at(null) }])).toBe(false);
    expect(hasPositivePoint(undefined)).toBe(false);
    expect(hasPositivePoint([{ data: at(0) }, { data: [0, 2] }])).toBe(true);
  });
});
