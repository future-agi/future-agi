// The grid footer is built from the rows it shows: it never says "each has
// an input and an expected result" over empty cells, and it says nothing
// about a column it has not seen in full.
import { describe, expect, it } from "vitest";
import { dataFooterText, dataHelpText, roleGap } from "../dataHelp";

const columns = [
  { id: "c1", name: "question", role: "input" },
  { id: "c2", name: "answer", role: "expected" },
];
const row = (id, question, answer) => ({
  row_id: id,
  c1: { cell_value: question },
  c2: { cell_value: answer },
});
const emptyRows = [row("r1", "", null), row("r2", "", ""), row("r3", "", "")];
const fullRows = [
  row("r1", "Where is my order?", "It ships today."),
  row("r2", "Refund?", "Yes, within 30 days."),
  row("r3", "Hi", "Hello"),
];

describe("footer help from the loaded rows", () => {
  it("names the empty columns instead of claiming every row has them", () => {
    const text = dataFooterText({
      kind: "rows",
      total: 3,
      shown: 3,
      columns,
      rows: emptyRows,
      rowsTotal: 3,
      version: 2,
    });
    expect(text).not.toMatch(/each has/);
    expect(text).not.toMatch(/expected result/);
    expect(text).toBe(
      "3 rows · all 3 rows have no question · all 3 rows have no answer · v2",
    );
    expect(
      dataHelpText({
        kind: "rows",
        total: 3,
        columns,
        rows: emptyRows,
        rowsTotal: 3,
      }).lead,
    ).toBe("3 rows. All 3 rows have no question · all 3 rows have no answer.");
  });

  it("says when more rows are on their way", () => {
    const text = (expected) =>
      dataFooterText({ kind: "rows", total: 6, shown: 6, expected });
    expect(text(1506)).toMatch(/^6 rows, still filling \(1,506 expected\)/);
    expect(text(undefined)).toMatch(/^6 rows · /);
  });

  it("offers a role for what it gives, not as needed for a run", () => {
    const text = dataFooterText({
      kind: "rows",
      total: 3,
      shown: 3,
      columns: columns.map((column) => ({ ...column, role: null })),
    });
    expect(text).toContain(
      "mark an expected column to compare answers with it",
    );
    expect(text).not.toMatch(/to run experiments/);
  });

  it("claims an input and an expected result when every row has both", () => {
    expect(
      dataFooterText({
        kind: "rows",
        total: 3,
        shown: 3,
        columns,
        rows: fullRows,
        rowsTotal: 3,
      }),
    ).toBe("3 rows · each has an input and an expected result");
  });

  it("counts some empty cells by column and keeps the filled role", () => {
    expect(
      dataFooterText({
        kind: "rows",
        total: 3,
        shown: 3,
        columns,
        rows: [fullRows[0], fullRows[1], row("r3", "Hi", "  ")],
        rowsTotal: 3,
      }),
    ).toBe("3 rows · each has an input · 1 row has no answer");
  });

  it("applies pending cell edits before counting", () => {
    const edits = [
      { op: "update_cell", row_id: "r1", column_id: "c1", value: "Hi" },
      { op: "update_cell", row_id: "r2", column_id: "c1", value: "Hey" },
      { op: "update_cell", row_id: "r3", column_id: "c1", value: "Yo" },
    ];
    expect(
      roleGap(columns, "input", { rows: emptyRows, rowsTotal: 3, edits }),
    ).toMatchObject({ column: "question", missing: 0, known: true });
    expect(
      dataFooterText({
        kind: "rows",
        total: 3,
        columns,
        rows: emptyRows,
        rowsTotal: 3,
        edits,
      }),
    ).toBe("3 rows · each has an input · all 3 rows have no answer");
  });

  it("says nothing about a column it has seen only in part", () => {
    const text = dataFooterText({
      kind: "rows",
      total: 248,
      shown: 248,
      columns,
      rows: fullRows,
      rowsTotal: 248,
      version: 6,
    });
    expect(text).toBe("248 rows · v6");
    expect(
      dataFooterText({
        kind: "rows",
        total: 248,
        columns,
        rows: [fullRows[0], row("r9", "Hi", ""), row("r10", "Yo", "")],
        rowsTotal: 248,
      }),
    ).toBe("248 rows · at least 2 rows have no answer");
  });
});
