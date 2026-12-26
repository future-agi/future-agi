import React from "react";
import { describe, expect, it, vi } from "vitest";
import { getTraceListColumnDefs } from "../common";
import { getSpanListColumnDefs } from "../SpanGrid";
import IPOPCell from "../Renderers/IPOPCell";
import IPOPTooltipComponent from "../Renderers/IPOPTooltipComponent";
import { boundObserveListRow } from "../observeListPayload";
import { CONTENT_UNAVAILABLE_VALUE } from "src/components/traceDetailDrawer/contentUnavailable";

vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("ag-grid-react", () => ({ AgGridReact: () => null }));
vi.mock("src/styles/clean-data-table.css", () => ({}));

// A row whose full input could not be read: `input` holds only the stored
// preview and the backend lists the side in `content_unavailable`.
const PREVIEW = "[preview] the first 200 characters";
const ROW = Object.freeze({
  input: PREVIEW,
  output: "the full output",
  content_unavailable: Object.freeze(["input"]),
});
const UNMARKED = Object.freeze({ input: PREVIEW, output: "the full output" });
const JSON_PREVIEW_OBJECT = {
  messages: [{ role: "user", content: "json preview token" }],
};
const JSON_PREVIEW = JSON.stringify(JSON_PREVIEW_OBJECT);
// JSON that is not an LLM request: the cell keeps it as JSON.
const PLAIN_JSON_OBJECT = { note: "json preview token" };
const PLAIN_JSON = JSON.stringify(PLAIN_JSON_OBJECT);

const buildCol = (build, id) => build({ id, name: id, isVisible: true });

// Call the column hooks exactly as AG Grid wires them: the real built colDef,
// the row, and the value from the column's own valueGetter unless a test pins
// it.
const wire = (build, id, data, value) => {
  const colDef = buildCol(build, id);
  const params = {
    value: value === undefined ? colDef.valueGetter({ data, colDef }) : value,
    colDef,
    data,
  };
  return {
    colDef,
    selected: colDef.cellRendererSelector(params),
    tooltip: colDef.tooltipValueGetter(params),
  };
};

describe.each([
  ["trace list", getTraceListColumnDefs],
  ["span list", getSpanListColumnDefs],
])("%s content_unavailable marker", (_name, build) => {
  it("routes a listed side to IPOPCell", () => {
    expect(wire(build, "input", ROW).selected?.component).toBe(IPOPCell);

    const outputListed = { ...UNMARKED, content_unavailable: ["output"] };
    expect(wire(build, "output", outputListed).selected?.component).toBe(
      IPOPCell,
    );
  });

  it.each(["", null])(
    "routes a listed side with an empty preview (%j) to IPOPCell",
    (empty) => {
      const row = { ...ROW, input: empty };
      expect(wire(build, "input", row, empty).selected?.component).toBe(
        IPOPCell,
      );
      // Same through the column's own valueGetter.
      expect(wire(build, "input", row).selected?.component).toBe(IPOPCell);
    },
  );

  it("leaves an unlisted side and unmarked rows to the existing rule", () => {
    // Empty values tell the marker rule apart: without it nothing renders
    // and the formatter shows "-".
    expect(
      wire(build, "output", { ...ROW, output: "" }, "").selected,
    ).toBeNull();
    expect(
      wire(build, "input", { ...UNMARKED, input: "" }, "").selected,
    ).toBeNull();
    expect(
      wire(build, "input", { ...UNMARKED, input: null }, null).selected,
    ).toBeNull();

    // A non-empty unlisted side routes exactly as on an unmarked row.
    expect(wire(build, "output", ROW).selected).toEqual(
      wire(build, "output", UNMARKED).selected,
    );
  });

  it("does not flag unknown sides in content_unavailable", () => {
    const unknown = { input: "", output: "", content_unavailable: ["foo"] };
    expect(wire(build, "input", unknown, "").selected).toBeNull();
    expect(wire(build, "input", unknown, "").tooltip).toBeNull();

    const unknownWithPreview = { ...UNMARKED, content_unavailable: ["foo"] };
    expect(wire(build, "input", unknownWithPreview).tooltip).toBe(PREVIEW);
  });

  it("uses IPOPTooltipComponent for input and output", () => {
    expect(buildCol(build, "input").tooltipComponent).toBe(
      IPOPTooltipComponent,
    );
    expect(buildCol(build, "output").tooltipComponent).toBe(
      IPOPTooltipComponent,
    );
  });

  it("hands the tooltip the marker value, never the preview", () => {
    const { tooltip } = wire(build, "input", ROW);
    expect(tooltip).toBe(CONTENT_UNAVAILABLE_VALUE);
    expect(tooltip).not.toBe(PREVIEW);

    // A JSON-string preview is not parsed and handed over either.
    const jsonRow = { ...ROW, input: JSON_PREVIEW };
    expect(wire(build, "input", jsonRow).tooltip).toBe(
      CONTENT_UNAVAILABLE_VALUE,
    );
    expect(wire(build, "input", jsonRow, JSON_PREVIEW).tooltip).toBe(
      CONTENT_UNAVAILABLE_VALUE,
    );

    // Nor an object preview the valueGetter normalises to JSON.
    const objectRow = { ...ROW, input: JSON_PREVIEW_OBJECT };
    expect(wire(build, "input", objectRow).tooltip).toBe(
      CONTENT_UNAVAILABLE_VALUE,
    );
  });

  it.each(["", null])(
    "still returns the marker value for an empty listed preview (%j)",
    (empty) => {
      const row = { ...ROW, input: empty };
      expect(wire(build, "input", row, empty).tooltip).toBe(
        CONTENT_UNAVAILABLE_VALUE,
      );
    },
  );

  it("keeps the existing tooltip value for an unlisted side and unmarked rows", () => {
    expect(wire(build, "output", ROW).tooltip).toBe("the full output");
    expect(wire(build, "input", UNMARKED).tooltip).toBe(PREVIEW);
    expect(wire(build, "input", { input: PLAIN_JSON }).tooltip).toEqual(
      PLAIN_JSON_OBJECT,
    );
    // An LLM request shows its user text, as the cell does (getLlmCellText).
    expect(wire(build, "input", { input: JSON_PREVIEW }).tooltip).toBe(
      "json preview token",
    );
    expect(wire(build, "input", { input: "" }, "").tooltip).toBeNull();
  });
});

describe("trace list content_unavailable marker subject", () => {
  it("passes subject trace to the cell and the tooltip", () => {
    const { colDef, selected } = wire(getTraceListColumnDefs, "input", ROW);
    expect(selected.component).toBe(IPOPCell);
    expect(selected.params).toEqual({ subject: "trace" });
    expect(colDef.tooltipComponentParams).toEqual({ subject: "trace" });

    const empty = wire(
      getTraceListColumnDefs,
      "input",
      { ...ROW, input: "" },
      "",
    );
    expect(empty.selected.params).toEqual({ subject: "trace" });
  });

  it("keeps the existing cell for a custom column on a marked row", () => {
    const custom = getTraceListColumnDefs({
      id: "metadata.note",
      name: "note",
      isVisible: true,
      groupBy: "Custom Columns",
    });
    const data = { ...ROW, "metadata.note": "kept" };
    const params = {
      value: custom.valueGetter({ data, colDef: custom }),
      colDef: custom,
      data,
    };
    expect(custom.tooltipComponentParams).toEqual({ subject: "trace" });
    expect(custom.cellRendererSelector(params)?.component).not.toBe(IPOPCell);
    expect(custom.tooltipValueGetter(params)).toBe("kept");
  });

  it("span list leaves the subject to the chip's default", () => {
    const { colDef, selected } = wire(getSpanListColumnDefs, "input", ROW);
    expect(selected).toEqual({ component: IPOPCell });
    expect(colDef.tooltipComponentParams).toBeUndefined();
  });
});

describe("list row bounding keeps content_unavailable", () => {
  it("keeps the marker on a bounded row", () => {
    expect(boundObserveListRow(ROW).content_unavailable).toEqual(["input"]);
  });
});
