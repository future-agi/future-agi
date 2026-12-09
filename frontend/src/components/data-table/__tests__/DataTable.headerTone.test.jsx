// A table can ask for stronger header text: the secondary text colour instead
// of the quieter subtitle grey, which reads faint on a short list.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import DataTable from "../DataTable";

const columns = [{ id: "name", accessorKey: "name", header: "Name" }];
const data = [{ id: "r1", name: "first" }];
const colorOf = (text) => getComputedStyle(text).color;
const title = () =>
  screen.getByText("Name", { selector: ".MuiDataGrid-columnHeaderTitle" });

afterEach(cleanup);

describe("DataTable header tone", () => {
  it("keeps the subtitle grey by default", () => {
    render(<DataTable columns={columns} data={data} rowCount={1} />);
    expect(colorOf(title())).toBe("rgb(113, 113, 122)");
  });

  it("draws a strong header at the default 12 px size, not the caption size", () => {
    render(
      <DataTable columns={columns} data={data} rowCount={1} strongHeader />,
    );
    expect(getComputedStyle(title()).fontSize).toBe("12px");
  });

  it("keeps the caption size for a default header", () => {
    render(<DataTable columns={columns} data={data} rowCount={1} />);
    expect(getComputedStyle(title()).fontSize).toBe("11px");
  });

  it("draws the header in the secondary text colour when asked", () => {
    render(
      <DataTable columns={columns} data={data} rowCount={1} strongHeader />,
    );
    expect(colorOf(title())).toBe("rgb(82, 82, 91)");
  });
});
