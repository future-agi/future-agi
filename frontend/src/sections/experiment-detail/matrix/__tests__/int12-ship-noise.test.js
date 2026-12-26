import { describe, expect, it } from "vitest";
import { compareRuns } from "src/sections/common/Runs/runNumbers";
import { pageShipLine } from "../pageShip";
import { shipLineOf } from "../verdictScope";
import { headerShipTone } from "../headerVerdict";

// 20 rows, one try each: `base` and `cand` list the rows each run passes.
function matrixOf(basePass, candPass, n = 20) {
  return {
    columns: { B: { label: "#3" }, C: { label: "#4" } },
    rows: Array.from({ length: n }, (_, i) => ({
      row_id: `r${i + 1}`,
      n: i + 1,
      cells: {
        B: { trials: [basePass.includes(i + 1) ? 1 : 0] },
        C: { trials: [candPass.includes(i + 1) ? 1 : 0] },
      },
    })),
  };
}
const range = (a, b) => Array.from({ length: b - a + 1 }, (_, i) => a + i);

// Within noise: baseline 18/20, candidate 17/20 (2 rows worse, 1 better).
const close = matrixOf(
  range(1, 18),
  [...range(1, 2), ...range(5, 19)].filter((r) => r !== 19).concat([19]),
);
// Beyond noise: baseline 18/20, candidate 10/20 (9 worse, 1 better).
const drop = matrixOf(range(1, 18), [1, 19, ...range(11, 18)]);

describe("int12 ship line follows the 95% range", () => {
  it("a within-noise drop is not Don't ship: it reads Too close to call", () => {
    const compare = compareRuns({
      matrix: close,
      baselineId: "B",
      candidateId: "C",
    });
    expect(compare.worse).toBeGreaterThan(0);
    const s = pageShipLine(compare, {
      cand: "llama-3.1-70b (#4)",
      base: "claude-sonnet (#3)",
    });
    expect(s.text).not.toMatch(/Don't ship/);
    expect(s.text).toMatch(/^Too close to call/);
    expect(s.tone).not.toBe("worse");
  });

  it("a drop whose whole range is below 0 still reads Don't ship", () => {
    const compare = compareRuns({
      matrix: drop,
      baselineId: "B",
      candidateId: "C",
    });
    const s = pageShipLine(compare, {
      cand: "llama-3.1-70b (#4)",
      base: "claude-sonnet (#3)",
    });
    expect(s.text).toMatch(/^Don't ship/);
    expect(s.tone).toBe("worse");
  });

  it("the run header tone is not worse for a within-noise drop", () => {
    expect(
      headerShipTone({
        matrix: close,
        runIds: ["B", "C"],
        baselineId: "B",
        cand: "C",
      }),
    ).not.toBe("worse");
    expect(
      headerShipTone({
        matrix: drop,
        runIds: ["B", "C"],
        baselineId: "B",
        cand: "C",
      }),
    ).toBe("worse");
  });
});

describe("int12 ship line row references are structured parts", () => {
  const items = [
    {
      runId: "C",
      label: "#4",
      compare: compareRuns({ matrix: drop, baselineId: "B", candidateId: "C" }),
    },
  ];
  const s = shipLineOf(items, {
    candId: "C",
    rowLabelOf: (id) => id.replace(/^r/, ""),
    baseLabel: "#3",
    candName: "llama-3.1-70b (#4)",
    baseName: "claude-sonnet (#3)",
  });

  it("names the first row as Row N, found after the model name", () => {
    expect(s.rowLabel).toBe("Row 2");
    expect(s.text.indexOf(s.rowLabel)).toBeGreaterThan(
      s.text.indexOf("llama-3.1-70b") + "llama-3.1-70b".length,
    );
  });

  it("returns text parts and rowRef parts, never digits inside a run name", () => {
    expect(Array.isArray(s.parts)).toBe(true);
    const refs = s.parts.filter((p) => p.rowRef != null);
    expect(refs.map((p) => p.rowRef)).toEqual([2, 3]);
    expect(refs.map((p) => p.text)).toEqual(["Row 2", "Row 3"]);
    const textParts = s.parts.filter((p) => p.rowRef == null);
    expect(textParts.some((p) => p.text.includes("llama-3.1-70b"))).toBe(true);
    expect(s.parts.map((p) => p.text).join("")).toBe(s.text);
  });
});
