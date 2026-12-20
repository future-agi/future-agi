// Boolean matrix trials (true / false) count as pass / fail everywhere the
// rail dot already reads them as such.
import { describe, expect, it } from "vitest";
import { railSets } from "../workspaceModel";
import { sortLaneIds } from "../LanePicker";

const matrix = (cellsByRow) => ({
  rows: cellsByRow.map((cells, i) => ({
    row_id: `r${i + 1}`,
    n: i + 1,
    label: `T${i + 1}`,
    cells,
  })),
});
const setsOf = (cellsByRow) =>
  railSets(matrix(cellsByRow), { runIds: ["A", "B"], baselineId: "A" });

describe("tc-cellpass-boolean", () => {
  it("a run that passes every boolean trial is not regressed or differing", () => {
    const sets = setsOf([
      { A: { trials: [1, 1] }, B: { trials: [true, true] } },
    ]);
    expect(sets.regressed).toEqual([]);
    expect(sets.differ).toEqual([]);
  });
  it("failed:any includes a boolean false trial", () => {
    const sets = setsOf([{ A: { trials: [1] }, B: { trials: [false] } }]);
    expect(sets["failed:any"]).toEqual(["r1"]);
    expect(sets["failed:B"]).toEqual(["r1"]);
  });
  it("the lane picker ranks boolean passes by score", () => {
    const cells = { X: { trials: [true, true] }, Y: { trials: [1, 0] } };
    expect(sortLaneIds(["A", "Y", "X"], "score", cells)).toEqual([
      "A",
      "X",
      "Y",
    ]);
  });
});
