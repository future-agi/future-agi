// A frozen (pinned-left) cell is opaque, so it must repeat the row's hover
// tint; otherwise a hovered row reads grey everywhere but its checkbox and
// name (Datasets list, 22 Dec).
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import DataTable from "../DataTable";

const COLUMNS = [
  { id: "name", accessorKey: "name", header: "Name", size: 400 },
  { id: "rows", accessorKey: "rows", header: "Rows", size: 400 },
];
const LAYOUT = {
  columns: [
    { id: "name", pinned: "left", hidden: false },
    { id: "rows", hidden: false },
  ],
  canMoveBy: () => ({ ok: false }),
};
const DATA = [{ id: "d1", name: "Temp", rows: 9 }];
const SCROLLER = "MuiDataGrid-virtualScroller";

let restore = () => {};
afterEach(() => {
  cleanup();
  restore();
});

const css = () =>
  [...document.querySelectorAll("style")].map((s) => s.textContent).join("\n");

// Every selector in the page's styles that ends with the given cell and
// carries a background image (the tint).
const tintedSelectors = (cell) =>
  [...css().matchAll(/([^{}]+)\{([^}]*)\}/g)]
    .filter(
      ([, sel, body]) =>
        sel.includes(cell) && /background-image:\s*linear-gradient/.test(body),
    )
    .map(([, sel]) => sel);

describe("DataTable frozen column hover", () => {
  it("tints the frozen cells with the row on hover and selection", async () => {
    const proto = HTMLElement.prototype;
    const own = (k, v) =>
      Object.defineProperty(proto, k, {
        configurable: true,
        get() {
          return this.classList?.contains(SCROLLER) ? v : 0;
        },
      });
    own("scrollWidth", 1200);
    own("clientWidth", 600);
    restore = () => {
      delete proto.scrollWidth;
      delete proto.clientWidth;
    };

    render(
      <DataTable
        columns={COLUMNS}
        data={DATA}
        rowCount={1}
        layout={LAYOUT}
        enableSelection
      />,
    );
    await screen.findByText("Temp");

    for (const field of ["name", "__check__"]) {
      const cell = `.MuiDataGrid-cell[data-field="${field}"]`;
      await waitFor(() => {
        const sels = tintedSelectors(cell);
        expect(sels.some((s) => s.includes(".MuiDataGrid-row:hover"))).toBe(
          true,
        );
        expect(sels.some((s) => s.includes(".Mui-selected"))).toBe(true);
      });
    }
  });
});
