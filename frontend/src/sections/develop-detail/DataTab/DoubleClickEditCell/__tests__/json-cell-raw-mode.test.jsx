import React, { createRef } from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import JsonCellEditor from "../JsonCellEditor";

/* eslint-disable react/prop-types */
vi.mock("@textea/json-viewer", () => ({
  defineDataType: (config) => config,
  JsonViewer: ({ value }) => (
    <pre data-testid="json-tree-viewer">{JSON.stringify(value)}</pre>
  ),
}));

vi.mock("../EditJson", () => ({
  default: ({ params, onClose, onCellValueChanged }) => (
    <div data-testid="raw-json-editor">
      <textarea data-testid="raw-json-input" defaultValue={params.value} />
      <pre data-testid="raw-json-initial">{params.value}</pre>
      <button
        type="button"
        onClick={() =>
          onCellValueChanged({ ...params, newValue: { a: 1, b: 2 } })
        }
      >
        Save Raw JSON
      </button>
      <button type="button" onClick={onClose}>
        Cancel Raw JSON
      </button>
    </div>
  ),
}));
/* eslint-enable react/prop-types */

afterEach(cleanup);

const mountEditor = (value) => {
  const ref = createRef();
  const onCellValueChanged = vi.fn();
  const api = {
    stopEditing: vi.fn(),
  };

  render(
    <JsonCellEditor
      ref={ref}
      value={value}
      api={api}
      node={{ data: { id: "row-1" } }}
      column={{ getColId: () => "payload" }}
      colDef={{
        field: "payload",
        cellEditorParams: { onCellValueChanged },
      }}
    />,
  );

  return { ref, api, onCellValueChanged };
};

describe("JsonCellEditor raw JSON mode", () => {
  it("toggles into raw mode, keeps Enter from closing the cell, and commits parsed JSON", () => {
    const { api, onCellValueChanged } = mountEditor(JSON.stringify({ a: 1 }));

    expect(screen.getByTestId("json-tree-viewer")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Edit Raw JSON/i }));

    expect(screen.getByTestId("raw-json-editor")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Apply Changes/i })).toBeNull();

    fireEvent.keyDown(window, { key: "Enter" });
    expect(api.stopEditing).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Save Raw JSON" }));

    expect(api.stopEditing).toHaveBeenCalledWith(true);
    expect(onCellValueChanged).toHaveBeenCalledTimes(1);
    expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
      JSON.stringify({ a: 1, b: 2 }),
    );
  });

  it("stops bubbling Enter keydowns inside raw mode before a parent native popup listener sees them", () => {
    const ref = createRef();
    const api = { stopEditing: vi.fn() };
    const parentKeyDown = vi.fn();

    const { container } = render(
      <div data-testid="popup-wrapper">
        <JsonCellEditor
          ref={ref}
          value={JSON.stringify({ a: 1 })}
          api={api}
          node={{ data: { id: "row-1" } }}
          column={{ getColId: () => "payload" }}
          colDef={{
            field: "payload",
            cellEditorParams: { onCellValueChanged: vi.fn() },
          }}
        />
      </div>,
    );

    const popupWrapper = container.querySelector('[data-testid="popup-wrapper"]');
    popupWrapper.addEventListener("keydown", parentKeyDown);

    fireEvent.click(screen.getByRole("button", { name: /Edit Raw JSON/i }));

    const rawInput = screen.getByTestId("raw-json-input");
    rawInput.dispatchEvent(
      new KeyboardEvent("keydown", { key: "Enter", bubbles: true }),
    );

    expect(parentKeyDown).not.toHaveBeenCalled();
    expect(api.stopEditing).not.toHaveBeenCalled();

    popupWrapper.removeEventListener("keydown", parentKeyDown);
  });
});
