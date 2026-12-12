import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import TextCellSheet from "../TextCellSheet";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const setup = () => {
  const api = {
    ensureIndexVisible: vi.fn(),
    ensureColumnVisible: vi.fn(),
    getHorizontalPixelRange: vi.fn(() => ({ left: 170 })),
  };
  const column = { getColId: () => "question" };
  const params = {
    api,
    column,
    node: { rowIndex: 7 },
    value: "Before editing",
    colDef: { headerName: "Question" },
  };
  const onClose = vi.fn();
  const write = vi.fn();
  const sheet = (open) => (
    <TextCellSheet
      open={open}
      params={params}
      onClose={onClose}
      onCellValueChanged={write}
    />
  );
  return { api, params, onClose, write, sheet };
};

describe("revealing the cell around the phone editor", () => {
  it("brings the target row to the top and aligns its column on open", () => {
    const { api, params, sheet } = setup();
    const { rerender } = render(sheet(false));
    expect(api.ensureIndexVisible).not.toHaveBeenCalled();
    expect(api.ensureColumnVisible).not.toHaveBeenCalled();

    rerender(sheet(true));
    expect(api.ensureIndexVisible).toHaveBeenCalledWith(7, "top");
    expect(api.ensureColumnVisible).toHaveBeenCalledWith(
      params.column,
      "start",
    );
  });

  it("realigns the column after writing the edited value", () => {
    const { api, onClose, params, write, sheet } = setup();
    render(sheet(true));
    api.ensureColumnVisible.mockClear();

    fireEvent.change(screen.getByRole("textbox", { name: "Question" }), {
      target: { value: "After editing" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(write).toHaveBeenCalledWith({
      ...params,
      newValue: "After editing",
    });
    expect(api.ensureColumnVisible).toHaveBeenCalledWith(
      params.column,
      "start",
    );
    expect(api.ensureColumnVisible.mock.invocationCallOrder[0]).toBeGreaterThan(
      write.mock.invocationCallOrder[0],
    );
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("syncs the header when the scrollbar still owns scrolling", () => {
    const { params, sheet } = setup();
    const { container } = render(
      <div className="ag-root-wrapper">
        <div className="ag-header-viewport" />
        <div className="ag-body-horizontal-scroll-viewport" />
        <div className="ag-row">
          <div>Before editing</div>
        </div>
      </div>,
    );
    params.event = { target: container.querySelector(".ag-row") };
    const header = container.querySelector(".ag-header-viewport");
    const scrollbar = container.querySelector(
      ".ag-body-horizontal-scroll-viewport",
    );
    header.scrollLeft = scrollbar.scrollLeft = 242;

    render(sheet(true));

    expect(header.scrollLeft).toBe(170);
    expect(scrollbar.scrollLeft).toBe(170);
  });

  it("makes room for a bottom row and restores the grid on close", () => {
    vi.spyOn(document.documentElement, "clientHeight", "get").mockReturnValue(
      844,
    );
    const { api, params, sheet } = setup();
    params.node.rowIndex = 11;
    const { container } = render(
      <div className="ag-root-wrapper" style={{ maxHeight: "600px" }}>
        <div className="ag-body-viewport">
          <div className="ag-row">Before editing</div>
        </div>
      </div>,
    );
    const grid = container.querySelector(".ag-root-wrapper");
    const body = container.querySelector(".ag-body-viewport");
    const row = container.querySelector(".ag-row");
    vi.spyOn(grid, "getBoundingClientRect").mockReturnValue({ top: 244 });
    vi.spyOn(body, "getBoundingClientRect").mockReturnValue({ top: 296 });
    vi.spyOn(row, "getBoundingClientRect").mockImplementation(() => ({
      bottom: grid.style.maxHeight === "600px" ? 804 : 660,
      height: 44,
    }));
    params.event = { target: row };

    const { rerender } = render(sheet(true));
    expect(grid.style.maxHeight).toBe("416px");
    expect(api.ensureIndexVisible).toHaveBeenNthCalledWith(2, 11, "top");

    rerender(sheet(false));
    expect(grid.style.maxHeight).toBe("600px");
  });
  it("keeps a bottom row above the sheet when the screen gets shorter", () => {
    const height = vi
      .spyOn(document.documentElement, "clientHeight", "get")
      .mockReturnValue(844);
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      cb(0);
      return 1;
    });
    const { params, sheet } = setup();
    params.node.rowIndex = 11;
    const { container } = render(
      <div className="ag-root-wrapper" style={{ maxHeight: "600px" }}>
        <div className="ag-body-viewport">
          <div className="ag-row">Before editing</div>
        </div>
      </div>,
    );
    const grid = container.querySelector(".ag-root-wrapper");
    const body = container.querySelector(".ag-body-viewport");
    const row = container.querySelector(".ag-row");
    vi.spyOn(grid, "getBoundingClientRect").mockReturnValue({ top: 244 });
    vi.spyOn(body, "getBoundingClientRect").mockReturnValue({ top: 296 });
    vi.spyOn(row, "getBoundingClientRect").mockImplementation(() => ({
      bottom: grid.style.maxHeight === "600px" ? 804 : 660,
      height: 44,
    }));
    params.event = { target: row };

    const { rerender } = render(sheet(true));
    expect(grid.style.maxHeight).toBe("416px");

    // The on-screen keyboard takes 144 px off the screen height.
    height.mockReturnValue(700);
    fireEvent(window, new Event("resize"));
    expect(grid.style.maxHeight).toBe("272px");

    rerender(sheet(false));
    expect(grid.style.maxHeight).toBe("600px");
  });
});
