import { describe, expect, it } from "vitest";
import { allChosenRowsEmpty, emptyRowsLine } from "../emptyRows";

const cols = [
  { id: "q", stats: { total: 3, empty_count: 3 } },
  { id: "a", stats: { total: 3, empty_count: 3 } },
];
const row = (q, a) => ({ q: { cell_value: q }, a: { cell_value: a } });

describe("allChosenRowsEmpty", () => {
  it("is true when every loaded chosen row has no value", () => {
    expect(
      allChosenRowsEmpty({
        columns: cols,
        rows: [row(null, ""), row("  ", null)],
        total: 2,
        wholeDataset: false,
      }),
    ).toBe(true);
  });

  it("is false when any chosen row has a value", () => {
    expect(
      allChosenRowsEmpty({
        columns: cols,
        rows: [row(null, null), row("hi", null)],
        total: 2,
      }),
    ).toBe(false);
  });

  it("claims nothing from a partial page of a chosen subset", () => {
    expect(
      allChosenRowsEmpty({
        columns: cols,
        rows: [row(null, null)],
        total: 5,
        wholeDataset: false,
      }),
    ).toBe(false);
  });

  it("reads column stats when the whole dataset is chosen", () => {
    expect(allChosenRowsEmpty({ columns: cols, rows: [], total: 300 })).toBe(
      true,
    );
    expect(
      allChosenRowsEmpty({
        columns: [cols[0], { id: "a", stats: { total: 3, empty_count: 1 } }],
        rows: [],
        total: 300,
      }),
    ).toBe(false);
  });

  it("claims nothing without columns", () => {
    expect(allChosenRowsEmpty({ columns: [], rows: [], total: 0 })).toBe(false);
  });
});

describe("emptyRowsLine", () => {
  it("names the number of chosen rows in plain words", () => {
    expect(emptyRowsLine(1)).toBe(
      "The 1 chosen row is empty, so every run would get blank input. Fill in the rows on the Data tab first.",
    );
    expect(emptyRowsLine(1200)).toMatch(/^All 1,200 chosen rows are empty,/);
    expect(emptyRowsLine(null)).toMatch(/^Every chosen row is empty,/);
  });
});
