import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SessionCellRenderer from "../SessionCellRenderer";
import { getSessionListColumnDef } from "../common";

it.each([
  [8799, "2h 26m"],
  [1703, "28m 23s"],
  [12.5, "12.5s"],
  [59.278, "59.3s"],
  [59.97, "1m"],
  [0.0421, "0.042s"],
  [0, "0s"],
])("writes a session of %s seconds as %s", (value, text) => {
  render(<SessionCellRenderer column={{ colId: "duration" }} value={value} />);
  expect(screen.getByText(text)).toBeInTheDocument();
});

describe("session cost display", () => {
  it.each([
    [1.2000000000000002, "$1.20"],
    [0, "$0.00"],
    [null, "-"],
    [undefined, "-"],
    [0.000001, "$0.000001"],
    [0.00000004, "$0.00000004"],
    [0.0015, "$0.0015"],
    [0.0123456, "$0.0123"],
    [0.0004567, "$0.000457"],
    [123.4567, "$123.46"],
  ])(
    "formats %s without losing zero, unknown or microdollars",
    (value, expected) => {
      const row = Object.freeze({ total_cost: value });
      render(
        <SessionCellRenderer
          column={{ colId: "total_cost" }}
          value={value}
          data={row}
        />,
      );
      expect(screen.getByText(expected)).toBeInTheDocument();
      expect(row.total_cost).toBe(value);
    },
  );

  it("keeps the underlying numeric field for sorting and filtering", () => {
    const column = getSessionListColumnDef({
      id: "total_cost",
      name: "Cost",
      isVisible: true,
      sortable: true,
    });
    expect(column.field).toBe("total_cost");
    expect(column.sortable).toBe(true);
    expect(column.valueGetter).toBeUndefined();
    expect(column.valueFormatter).toBeUndefined();
    expect(column.cellRenderer).toBe(SessionCellRenderer);
  });
});
