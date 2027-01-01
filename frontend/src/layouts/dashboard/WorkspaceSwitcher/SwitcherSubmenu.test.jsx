import React from "react";
import PropTypes from "prop-types";
import Popover from "@mui/material/Popover";
import zIndex from "@mui/material/styles/zIndex";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";

import SwitcherSubmenu from "./SwitcherSubmenu";

const setNarrow = (narrow) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: narrow && query.includes("max-width"),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

function Harness({ setOpen = vi.fn() }) {
  const [anchor, setAnchor] = React.useState(null);
  return (
    <div>
      <div data-testid="sidebar" style={{ overflow: "hidden", width: 200 }}>
        <div ref={setAnchor}>row</div>
        <button type="button">outside</button>
        <SwitcherSubmenu
          open={Boolean(anchor)}
          anchorEl={anchor}
          setOpen={setOpen}
          label="Appearance"
        >
          {() => <button type="button">Light</button>}
        </SwitcherSubmenu>
      </div>
    </div>
  );
}

Harness.propTypes = { setOpen: PropTypes.func };

describe("SwitcherSubmenu", () => {
  afterEach(() => setNarrow(false));

  it("renders outside the sidebar on a wide screen so it cannot be clipped", () => {
    setNarrow(false);
    render(<Harness />);

    const panel = screen.getByRole("group", { name: "Appearance" });
    expect(screen.getByTestId("sidebar").contains(panel)).toBe(false);
  });

  it("renders outside the sidebar on a narrow screen, above the open menu", () => {
    setNarrow(true);
    render(<Harness />);

    const panel = screen.getByRole("group", { name: "Appearance" });
    // The narrow layout is on.
    expect(panel).toHaveStyle({ width: "calc(100vw - 32px)" });
    expect(screen.getByTestId("sidebar").contains(panel)).toBe(false);
    const layer = panel.parentElement;
    expect(layer.parentElement).toBe(document.body);
    expect(Number(layer.style.zIndex)).toBeGreaterThan(zIndex.modal);
  });

  it("closes when focus leaves the panel", () => {
    setNarrow(false);
    const setOpen = vi.fn();
    render(<Harness setOpen={setOpen} />);

    fireEvent.blur(screen.getByRole("group", { name: "Appearance" }), {
      relatedTarget: screen.getByText("outside"),
    });

    expect(setOpen).toHaveBeenCalledWith(false);
  });

  it("stays open when focus is pulled away during a mouse press", () => {
    setNarrow(false);
    const setOpen = vi.fn();
    render(<Harness setOpen={setOpen} />);
    const panel = screen.getByRole("group", { name: "Appearance" });

    fireEvent.mouseDown(screen.getByText("Light"));
    fireEvent.blur(panel, { relatedTarget: screen.getByText("outside") });

    expect(setOpen).not.toHaveBeenCalled();
  });

  it("closes on blur again once the mouse is released", () => {
    setNarrow(false);
    const setOpen = vi.fn();
    render(<Harness setOpen={setOpen} />);
    const panel = screen.getByRole("group", { name: "Appearance" });

    fireEvent.mouseDown(screen.getByText("Light"));
    fireEvent.mouseUp(document);
    fireEvent.blur(panel, { relatedTarget: screen.getByText("outside") });

    expect(setOpen).toHaveBeenCalledWith(false);
  });

  it("lets a user select a workspace on narrow viewports", () => {
    setNarrow(true);
    const onSelect = vi.fn();
    const setOpen = vi.fn();

    function NarrowMenuHarness() {
      const [row, setRow] = React.useState(null);
      return (
        <>
          <Popover open disableEnforceFocus anchorEl={document.body}>
            <div ref={setRow}>Workspace A</div>
          </Popover>
          {row && (
            <SwitcherSubmenu
              open
              anchorEl={row}
              setOpen={setOpen}
              label="Workspaces"
            >
              {() => (
                <button type="button" onClick={() => onSelect("ws-b")}>
                  Workspace B
                </button>
              )}
            </SwitcherSubmenu>
          )}
        </>
      );
    }

    render(<NarrowMenuHarness />);

    const panel = screen.getByRole("group", { name: "Workspaces" });
    const layer = panel.parentElement;
    expect(layer.parentElement).toBe(document.body);
    expect(panel).toHaveStyle({ width: "calc(100vw - 32px)" });
    expect(Number(layer.style.zIndex)).toBeGreaterThan(zIndex.modal);

    fireEvent.click(screen.getByRole("button", { name: "Workspace B" }));
    expect(onSelect).toHaveBeenCalledWith("ws-b");
  });
});
