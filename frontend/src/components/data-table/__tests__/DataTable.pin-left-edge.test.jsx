// A frozen (pinned-left) column draws its edge line only once rows slide
// under it. At rest, the line read as a stray divider before the next column
// (Datasets list, 18 Dec).
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import DataTable from "../DataTable";

const COLUMNS = [
  { id: "name", accessorKey: "name", header: "Name", size: 400 },
  { id: "rows", accessorKey: "rows", header: "Rows", size: 400 },
  { id: "updated", accessorKey: "updated", header: "Updated", size: 400 },
];
const LAYOUT = {
  columns: [
    { id: "name", pinned: "left", hidden: false },
    { id: "rows", hidden: false },
    { id: "updated", hidden: false },
  ],
  canMoveBy: () => ({ ok: false }),
};
const DATA = [{ id: "d1", name: "Temp", rows: 9, updated: "May 14" }];
const SCROLLER = "MuiDataGrid-virtualScroller";

let restore = () => {};
afterEach(() => {
  cleanup();
  restore();
});

describe("DataTable frozen column edge", () => {
  it("is transparent at rest and appears once the table scrolls sideways", async () => {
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
      <DataTable columns={COLUMNS} data={DATA} rowCount={1} layout={LAYOUT} />,
    );
    await screen.findByText("Temp");
    const scroller = await waitFor(() => {
      const el = document.querySelector(`.${SCROLLER}`);
      expect(el).not.toBeNull();
      return el;
    });
    const root = scroller.closest(".MuiDataGrid-root").parentElement;
    await waitFor(() =>
      expect(root.style.getPropertyValue("--fa-pin-left-edge")).toBe(
        "transparent",
      ),
    );

    scroller.scrollLeft = 120;
    await act(async () => {
      scroller.dispatchEvent(new Event("scroll"));
    });
    expect(root.style.getPropertyValue("--fa-pin-left-edge")).not.toBe(
      "transparent",
    );
  });
});
