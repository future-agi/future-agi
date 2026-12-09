// The grid's text cell editor (1440): a compact anchored editor, no free
// resize handle over the rows, about six lines tall with a scroll, and the
// Enter / Esc hints.
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/dom";
import TextCellEditor from "../TextCellEditor";

const mount = (value = "hello") => {
  const api = { stopEditing: vi.fn() };
  const editor = new TextCellEditor();
  editor.init({ value, api, colDef: { headerName: "Question" } });
  document.body.appendChild(editor.getGui());
  editor.afterGuiAttached();
  return { api, ref: { current: editor }, box: screen.getByRole("textbox") };
};

afterEach(() => {
  document.body.innerHTML = "";
});

describe("Text cell editor", () => {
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

  it("Enter saves and Shift+Enter keeps typing", () => {
    const { box, api } = mount();
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(api.stopEditing).not.toHaveBeenCalled();
    fireEvent.keyDown(box, { key: "Enter" });
    expect(api.stopEditing).toHaveBeenCalledWith();
  });

  it("Esc cancels the edit", () => {
    const { box, api } = mount();
    fireEvent.keyDown(box, { key: "Escape" });
    expect(api.stopEditing).toHaveBeenCalledWith(true);
  });
});
