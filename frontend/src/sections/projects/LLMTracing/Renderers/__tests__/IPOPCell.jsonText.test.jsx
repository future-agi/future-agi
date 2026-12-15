import React from "react";
import { describe, expect, it } from "vitest";
import { render } from "src/utils/test-utils";
import IPOPCell from "../IPOPCell";
import { getTraceListColumnDefs } from "../../common";

// The Observe Traces and Spans grids render their Input and Output columns
// with IPOPCell. The trace drawer's preview shows a JSON payload as JSON text
// ({"city":"Accra"}); the grid cell must show the same text, not a
// JS-object-like rendering ({city: "Accra"}).

const OBJECT_OUTPUT = { city: "Accra" };
const JSON_TEXT = '{"city":"Accra"}';

// Render a cell the way the Traces grid does: the column's valueGetter turns
// the row value into the cell value, and cellRendererSelector picks the cell.
const renderGridCell = (colId, rowValue) => {
  const colDef = getTraceListColumnDefs({
    id: colId,
    name: colId === "input" ? "Input" : "Output",
    isVisible: true,
  });
  const data = { trace_id: "trace-1", [colId]: rowValue };
  const value = colDef.valueGetter({ data, colDef });
  const selected = colDef.cellRendererSelector({ value, data, colDef });
  const Cell = selected.component;
  return render(<Cell value={value} data={data} colDef={colDef} />);
};

describe("Observe Input/Output cells show JSON as JSON text", () => {
  it.each([
    ["output", "an object", OBJECT_OUTPUT],
    ["output", "a JSON string", JSON_TEXT],
    ["output", "a pretty-printed JSON string", '{\n  "city": "Accra"\n}'],
    ["input", "an object", OBJECT_OUTPUT],
    ["input", "a JSON string", JSON_TEXT],
  ])(
    "the traces grid %s cell shows %s as the preview's JSON text",
    (colId, _label, rowValue) => {
      const { container } = renderGridCell(colId, rowValue);
      expect(container.querySelector(".ipop-cell").textContent).toBe(JSON_TEXT);
    },
  );

  it("the traces grid output cell shows a JSON array as JSON text", () => {
    const { container } = renderGridCell("output", [
      { city: "Accra" },
      "Lagos",
    ]);
    expect(container.querySelector(".ipop-cell").textContent).toBe(
      '[{"city":"Accra"},"Lagos"]',
    );
  });

  it("a plain text output stays as written, without added quotes", () => {
    const { container } = renderGridCell("output", "The weather is sunny");
    expect(container.querySelector(".ipop-cell").textContent).toBe(
      "The weather is sunny",
    );
  });

  it("a JSON scalar string stays as written", () => {
    const { container } = render(<IPOPCell value="42" />);
    expect(container.querySelector(".ipop-cell").textContent).toBe("42");
  });

  // The Spans grid hands IPOPCell the same JSON.stringify'd cell value
  // (SpanGrid's input/output valueGetter) and an object when no getter ran.
  it.each([
    ["the stringified cell value", JSON.stringify(OBJECT_OUTPUT)],
    ["a raw object", OBJECT_OUTPUT],
  ])("the span cell shows %s as JSON text", (_label, value) => {
    const { container } = render(<IPOPCell value={value} />);
    expect(container.querySelector(".ipop-cell").textContent).toBe(JSON_TEXT);
  });
});
