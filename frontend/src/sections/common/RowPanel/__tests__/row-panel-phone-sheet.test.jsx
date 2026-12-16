import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import RowPanelShell, { RowPanelSheetFloor } from "../RowPanelShell";

const original = window.matchMedia;
afterEach(() => {
  cleanup();
  window.matchMedia = original;
});

const mount = (width, onClose = vi.fn(), floor) => {
  installViewport(width);
  const shell = (
    <RowPanelShell
      open
      onClose={onClose}
      overlayBelow={1280}
      grid={<div>grid</div>}
      header={{ title: "Row 1", onPrev: vi.fn(), onNext: vi.fn() }}
    >
      <div>body</div>
    </RowPanelShell>
  );
  render(
    floor === undefined ? (
      shell
    ) : (
      <RowPanelSheetFloor.Provider value={floor}>
        {shell}
      </RowPanelSheetFloor.Provider>
    ),
  );
  return onClose;
};

describe("Row panel on a phone", () => {
  it("opens as a full-screen sheet over the page at 390 px", () => {
    mount(390);
    const sheet = screen.getByTestId("row-panel-sheet");
    expect(getComputedStyle(sheet).position).toBe("fixed");
    expect(within(sheet).getByTestId("row-panel")).toBeTruthy();
  });

  it("covers the whole screen when its host sets no floor", () => {
    mount(390);
    const style = getComputedStyle(screen.getByTestId("row-panel-sheet"));
    expect(style.top).toBe("0px");
    expect(style.bottom).toBe("0px");
  });

  it("starts below the floor its host sets, so the page heading above stays in view", () => {
    mount(390, vi.fn(), 369);
    const style = getComputedStyle(screen.getByTestId("row-panel-sheet"));
    expect(style.position).toBe("fixed");
    expect(style.top).toBe("369px");
    expect(style.bottom).toBe("0px");
    expect(style.left).toBe("0px");
    expect(style.right).toBe("0px");
    expect(screen.getByRole("button", { name: "Back to rows" })).toBeVisible();
  });

  it("keeps a usable sheet when the floor would leave too little room", () => {
    const height = window.innerHeight;
    mount(360, vi.fn(), height - 40);
    const top = parseFloat(
      getComputedStyle(screen.getByTestId("row-panel-sheet")).top,
    );
    expect(top).toBeLessThanOrEqual(height - 320);
    expect(top).toBeGreaterThanOrEqual(0);
  });

  it("has its own Back button that closes the row", () => {
    const onClose = mount(390);
    fireEvent.click(screen.getByRole("button", { name: "Back to rows" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("names the row once, in the sheet's top bar", () => {
    mount(390);
    expect(screen.getAllByText("Row 1")).toHaveLength(1);
    expect(
      within(screen.getByTestId("row-panel-sheet-bar")).getByText("Row 1"),
    ).toBeTruthy();
  });

  it("is not a sheet on a tablet width that still covers the grid", () => {
    mount(900);
    expect(screen.queryByTestId("row-panel-sheet")).toBeNull();
    expect(screen.queryByRole("button", { name: "Back to rows" })).toBeNull();
    expect(screen.getByTestId("row-panel")).toBeTruthy();
  });

  it("is not a sheet on a desktop width", () => {
    mount(1440);
    expect(screen.queryByTestId("row-panel-sheet")).toBeNull();
    expect(screen.queryByRole("button", { name: "Back to rows" })).toBeNull();
  });
});
