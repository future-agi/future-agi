import React from "react";
import { describe, expect, it, vi } from "vitest";
import { getTraceListColumnDefs } from "../common";
import { getSpanListColumnDefs } from "../SpanGrid";
import IPOPCell from "../Renderers/IPOPCell";
import IPOPTooltipComponent from "../Renderers/IPOPTooltipComponent";
import { boundObserveListRow } from "../observeListPayload";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";

vi.mock("src/components/iconify", () => ({
  default: (props) => <span aria-label={props["aria-label"]} />,
}));
vi.mock("ag-grid-react", () => ({ AgGridReact: () => null }));
vi.mock("src/styles/clean-data-table.css", () => ({}));

// The trace and span list endpoints mark a row whose input or output is only
// the stored preview with `content_unavailable`. Both grids must route that
// side to IPOPCell (which shows the marker) and must never hand the preview
// to the hover tooltip as the full value.
const PREVIEW = "[preview] the first 200 characters";

const row = Object.freeze({
  input: PREVIEW,
  output: "the full output",
  content_unavailable: ["input"],
});

const builders = [
  ["trace list (getTraceListColumnDefs)", getTraceListColumnDefs],
  ["span list (getSpanListColumnDefs)", getSpanListColumnDefs],
];

describe.each(builders)("%s content_unavailable", (_name, build) => {
  // Pass the real built colDef so the selector and tooltip getter read the
  // column from colDef.context.sourceColumn, exactly as the grid wires it.
  const colDefFor = (id) => build({ id, name: id, isVisible: true });
  const select = (id, value, data) => {
    const colDef = colDefFor(id);
    return colDef.cellRendererSelector({ value, colDef, data });
  };
  const tooltip = (id, value, data) => {
    const colDef = colDefFor(id);
    return colDef.tooltipValueGetter({ value, colDef, data });
  };

  it("routes a listed side to IPOPCell", () => {
    expect(select("input", PREVIEW, row)?.component).toBe(IPOPCell);
  });

  it("routes a listed side with an empty preview to IPOPCell", () => {
    expect(select("input", null, row)?.component).toBe(IPOPCell);
    expect(select("input", "", row)?.component).toBe(IPOPCell);
  });

  it("keeps the unlisted side and unmarked rows as before", () => {
    expect(select("output", row.output, row)?.component).toBe(IPOPCell);
    expect(select("input", "hello", { input: "hello" })?.component).toBe(
      IPOPCell,
    );
    expect(select("input", null, { input: null })).toBeNull();
    expect(select("output", null, row)).toBeNull();
  });

  it("does not flag an unknown side", () => {
    const odd = { input: null, content_unavailable: ["metadata"] };
    expect(select("input", null, odd)).toBeNull();
  });

  it("uses IPOPTooltipComponent for input and output", () => {
    expect(colDefFor("input").tooltipComponent).toBe(IPOPTooltipComponent);
    expect(colDefFor("output").tooltipComponent).toBe(IPOPTooltipComponent);
  });

  it("never hands the preview of a listed side to the tooltip", () => {
    const value = tooltip("input", PREVIEW, row);
    expect(value).not.toBeNull();
    expect(value).not.toBe(PREVIEW);
    expect(value).toBe(CONTENT_UNAVAILABLE_VALUE);
  });

  it("never hands a JSON preview of a listed side to the tooltip", () => {
    const json = JSON.stringify({ messages: [{ content: PREVIEW }] });
    const value = tooltip("input", json, { ...row, input: json });
    expect(value).toBe(CONTENT_UNAVAILABLE_VALUE);
    expect(JSON.stringify(value)).not.toContain("[preview]");
  });

  it("still shows the tooltip of a listed side whose preview is empty", () => {
    expect(tooltip("input", null, row)).toBe(CONTENT_UNAVAILABLE_VALUE);
  });

  it("keeps the tooltip value of the unlisted side and unmarked rows", () => {
    expect(tooltip("output", row.output, row)).toBe("the full output");
    expect(tooltip("input", "hello", { input: "hello" })).toBe("hello");
    expect(tooltip("input", '{"a":1}', { input: { a: 1 } })).toEqual({
      a: 1,
    });
    expect(tooltip("input", null, { input: null })).toBeNull();
  });
});

describe("trace list content_unavailable marker subject", () => {
  it("tells the cell and the tooltip that the row is a trace", () => {
    const colDef = getTraceListColumnDefs({
      id: "input",
      name: "input",
      isVisible: true,
    });
    const selected = colDef.cellRendererSelector({
      value: PREVIEW,
      colDef,
      data: row,
    });
    expect(selected.params).toEqual({ subject: "trace" });
    expect(colDef.tooltipComponentParams).toEqual({ subject: "trace" });
  });
});

// Rows reach the grid through boundObserveListRow; the marker must survive it.
describe("list row bounding keeps content_unavailable", () => {
  it("keeps the marker array on the bounded row", () => {
    expect(boundObserveListRow(row).content_unavailable).toEqual(["input"]);
  });
});
