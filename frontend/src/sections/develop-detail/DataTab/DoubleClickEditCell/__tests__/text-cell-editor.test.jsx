// The grid's text cell editor (1440): a compact anchored editor, no free
// resize handle over the rows, about six lines tall with a scroll, and the
// Enter / Esc hints.
import {
  createEvent,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/dom";
import {
  AllCommunityModule,
  ModuleRegistry,
  createGrid,
} from "ag-grid-community";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { suppressTabAtGridEnd } from "src/sections/common/ux/gridTabEnd";
import TextCellEditor from "../TextCellEditor";

ModuleRegistry.registerModules([AllCommunityModule]);

const mount = (value = "hello") => {
  const api = { stopEditing: vi.fn() };
  const editor = new TextCellEditor();
  editor.init({ value, api, colDef: { headerName: "Question" } });
  document.body.appendChild(editor.getGui());
  editor.afterGuiAttached();
  return { api, ref: { current: editor }, box: screen.getByRole("textbox") };
};

describe("Text cell editor", () => {
  afterEach(() => {
    document.body.innerHTML = "";
  });

  it("starts with the cell's value and returns what was typed", () => {
    const { box, ref } = mount("hello");
    expect(box).toHaveValue("hello");
    fireEvent.change(box, { target: { value: "hello world" } });
    expect(ref.current.getValue()).toBe("hello world");
  });

  it("has no resize handle", () => {
    const { box } = mount();
    expect(getComputedStyle(box).resize).toBe("none");
  });

  it("is capped at about six lines and scrolls past that", () => {
    const { box } = mount("a\n".repeat(30));
    const wrap = box.closest("[data-testid='text-cell-editor']");
    expect(wrap).not.toBeNull();
    expect(getComputedStyle(wrap).width).toBe("360px");
    expect(box.getAttribute("rows")).toBeNull();
    expect(getComputedStyle(box).overflowY).not.toBe("visible");
  });

  it("shows the Enter and Esc hints", () => {
    mount();
    expect(screen.getByText("Enter to save")).toBeVisible();
    expect(screen.getByText("Esc to cancel")).toBeVisible();
    expect(screen.getByText("Shift+Enter for a new line")).toBeVisible();
  });

  it("Enter saves while Shift+Enter and IME Enter stay in the editor", () => {
    const { box, api } = mount();
    const parentKeyDown = vi.fn();
    document.body.addEventListener("keydown", parentKeyDown);

    try {
      const shiftEnter = createEvent.keyDown(box, {
        key: "Enter",
        shiftKey: true,
      });
      fireEvent(box, shiftEnter);
      expect(shiftEnter.defaultPrevented).toBe(false);
      expect(parentKeyDown).not.toHaveBeenCalled();
      expect(api.stopEditing).not.toHaveBeenCalled();

      const imeEnter = createEvent.keyDown(box, {
        key: "Enter",
        isComposing: true,
      });
      fireEvent(box, imeEnter);
      expect(imeEnter.defaultPrevented).toBe(false);
      expect(parentKeyDown).not.toHaveBeenCalled();
      expect(api.stopEditing).not.toHaveBeenCalled();

      const plainEnter = createEvent.keyDown(box, { key: "Enter" });
      fireEvent(box, plainEnter);
      expect(plainEnter.defaultPrevented).toBe(true);
      expect(parentKeyDown).not.toHaveBeenCalled();
      expect(api.stopEditing).toHaveBeenCalledWith();
    } finally {
      document.body.removeEventListener("keydown", parentKeyDown);
    }
  });

  it("Esc cancels the edit", () => {
    const { box, api } = mount();
    const escape = createEvent.keyDown(box, { key: "Escape" });
    fireEvent(box, escape);
    expect(escape.defaultPrevented).toBe(true);
    expect(api.stopEditing).toHaveBeenCalledWith(true);
  });
});

describe("Text cell editor inside AG Grid", () => {
  let host;
  let api;
  let onCellValueChanged;

  const editing = () =>
    api.getEditingCells().map((c) => `${c.rowIndex}:${c.column.getColId()}`);

  beforeEach(() => {
    // Supply the geometry jsdom omits; AG Grid handles editing and keys itself.
    vi.spyOn(HTMLElement.prototype, "offsetParent", "get").mockImplementation(
      function () {
        return this.parentElement;
      },
    );
    vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockReturnValue(800);
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(400);
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      top: 0,
      left: 0,
      width: 800,
      height: 400,
      right: 800,
      bottom: 400,
      toJSON: () => ({}),
    });
    onCellValueChanged = vi.fn();
    host = document.createElement("div");
    host.style.cssText = "width:800px;height:400px";
    document.body.append(host);
    api = createGrid(host, {
      columnDefs: [
        { field: "question", cellEditor: TextCellEditor },
        { field: "expected_answer", cellEditor: TextCellEditor },
      ],
      defaultColDef: {
        editable: true,
        cellDataType: false,
        cellEditorPopup: true,
        suppressKeyboardEvent: suppressTabAtGridEnd,
      },
      rowData: [
        { question: "one", expected_answer: "red" },
        { question: "two", expected_answer: "blue" },
      ],
      onCellValueChanged,
      stopEditingWhenCellsLoseFocus: true,
      suppressColumnVirtualisation: true,
      suppressRowVirtualisation: true,
      animateRows: false,
      rowHeight: 30,
      headerHeight: 30,
      popupParent: document.body,
    });
  });

  afterEach(() => {
    api?.destroy();
    api = undefined;
    host?.remove();
    host = undefined;
    document.body.innerHTML = "";
    vi.restoreAllMocks();
  });

  it("Shift+Enter keeps editing and Enter saves multiline text", async () => {
    await waitFor(() =>
      expect(
        host.querySelector('[row-index="0"] [col-id="question"]'),
      ).not.toBeNull(),
    );
    api.setFocusedCell(0, "question");
    api.startEditingCell({ rowIndex: 0, colKey: "question" });
    const editor = await within(document.body).findByTestId("text-cell-editor");
    const box = within(editor).getByRole("textbox");
    box.focus();

    fireEvent.input(box, { target: { value: "first line" } });
    const shiftEnter = createEvent.keyDown(box, {
      key: "Enter",
      code: "Enter",
      keyCode: 13,
      which: 13,
      shiftKey: true,
    });
    fireEvent(box, shiftEnter);

    expect(shiftEnter.defaultPrevented).toBe(false);
    expect(editing()).toEqual(["0:question"]);
    expect(onCellValueChanged).not.toHaveBeenCalled();
    expect(screen.getByTestId("text-cell-editor")).toBe(editor);

    fireEvent.input(box, { target: { value: "first line\nsecond line" } });
    const enter = createEvent.keyDown(box, {
      key: "Enter",
      code: "Enter",
      keyCode: 13,
      which: 13,
    });
    fireEvent(box, enter);

    await waitFor(() => expect(editing()).toEqual([]));
    expect(enter.defaultPrevented).toBe(true);
    expect(onCellValueChanged).toHaveBeenCalledTimes(1);
    expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
      "first line\nsecond line",
    );
    expect(api.getDisplayedRowAtIndex(0).data.question).toBe(
      "first line\nsecond line",
    );
  });

  it("Escape cancels an edited multiline cell without committing", async () => {
    await waitFor(() =>
      expect(
        host.querySelector('[row-index="0"] [col-id="question"]'),
      ).not.toBeNull(),
    );
    api.setFocusedCell(0, "question");
    api.startEditingCell({ rowIndex: 0, colKey: "question" });
    const editor = await within(document.body).findByTestId("text-cell-editor");
    const box = within(editor).getByRole("textbox");
    box.focus();

    fireEvent.input(box, { target: { value: "first line\nsecond line" } });
    const escape = createEvent.keyDown(box, {
      key: "Escape",
      code: "Escape",
      keyCode: 27,
      which: 27,
    });
    fireEvent(box, escape);

    await waitFor(() => expect(editing()).toEqual([]));
    expect(escape.defaultPrevented).toBe(true);
    expect(onCellValueChanged).not.toHaveBeenCalled();
    expect(api.getDisplayedRowAtIndex(0).data.question).toBe("one");
  });
});
