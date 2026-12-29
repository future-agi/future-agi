// The sort arrow sits right after its header label (not pushed to the far
// edge of the column), and the hover-select checkbox column is just the
// box's room, not the grid's 50 px checkbox or 100 px string-column width.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render } from "src/utils/test-utils";
import DataTable from "../DataTable";
import { HOVER_CHECK_WIDTH } from "../constants";

afterEach(cleanup);

const COLUMNS = [
  { id: "name", accessorKey: "name", header: "Name" },
  { id: "created", accessorKey: "created", header: "Created", size: 128 },
];

const table = () =>
  render(
    <DataTable
      ariaLabel="Datasets"
      columns={COLUMNS}
      data={[{ id: "1", name: "a", created: "b" }]}
      rowCount={1}
      sorting={[{ id: "created", desc: true }]}
      onSortingChange={() => {}}
      enableSelection
      selectOnHover
    />,
  );

describe("sorted header", () => {
  it("keeps the sort arrow next to the label: the label box does not stretch", () => {
    const { container } = table();
    const header = container.querySelector('[data-field="created"]');
    const content = header.querySelector(
      ".MuiDataGrid-columnHeaderTitleContainerContent",
    );
    expect(getComputedStyle(content).flexGrow).toBe("0");
    // the arrow is still in the same header, after the label
    const arrow = header.querySelector(".MuiDataGrid-iconButtonContainer");
    expect(
      Boolean(
        content.compareDocumentPosition(arrow) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
  });
});

describe("hover-select checkbox gutter", () => {
  it("is only as wide as the box: the rendered column is not a blank gutter", () => {
    const { container } = table();
    // The grid reads a width of 0 as unset and drew a 100 px column, so the
    // Name column started far from the table edge. Read what it renders.
    const header = container.querySelector(
      '.MuiDataGrid-columnHeader[data-field="__check__"]',
    );
    expect(header).not.toBeNull();
    expect(header.style.width).toBe(`${HOVER_CHECK_WIDTH}px`);
    expect(HOVER_CHECK_WIDTH).toBeGreaterThanOrEqual(26);
    expect(HOVER_CHECK_WIDTH).toBeLessThanOrEqual(32);
    const cell = container.querySelector(".MuiDataGrid-cellCheckbox");
    expect(cell).not.toBeNull();
    expect(cell.style.minWidth).toBe(`${HOVER_CHECK_WIDTH}px`);
    expect(getComputedStyle(cell).overflow).toBe("visible");
    // jsdom ignores selector specificity, so read the rule itself: the box
    // is placed inside its own column.
    const css = [...document.querySelectorAll("style")]
      .map((node) => node.textContent)
      .join("\n");
    expect(css).toMatch(
      /\.MuiDataGrid-cellCheckbox \.MuiCheckbox-root[^{]*\{position:absolute/,
    );
  });

  it("is narrower than the grid default of 50 px", () => {
    expect(HOVER_CHECK_WIDTH).toBeLessThanOrEqual(40);
    const { container } = table();
    expect(container.querySelector('[data-field="__check__"]')).not.toBeNull();
  });
});
