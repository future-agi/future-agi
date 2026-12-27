import React, { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import SideDrawer, { SIDE_DRAWER_WIDTHS } from "../SideDrawer";

const theme = createTheme();

function renderDrawer(props) {
  return render(
    <ThemeProvider theme={theme}>
      <SideDrawer open {...props}>
        <div>Drawer body</div>
      </SideDrawer>
    </ThemeProvider>,
  );
}

function NestedDrawerHarness() {
  const [outerOpen, setOuterOpen] = useState(false);
  const [innerOpen, setInnerOpen] = useState(false);

  return (
    <ThemeProvider theme={theme}>
      <button type="button" onClick={() => setOuterOpen(true)}>
        Open outer
      </button>
      <SideDrawer
        open={outerOpen}
        size="md"
        onClose={() => setOuterOpen(false)}
      >
        <button type="button" onClick={() => setInnerOpen(true)}>
          Open inner
        </button>
        <button type="button" onClick={() => setOuterOpen(false)}>
          Close outer
        </button>
      </SideDrawer>
      <SideDrawer
        open={innerOpen}
        size="sm"
        overlay
        onClose={() => setInnerOpen(false)}
      >
        <button type="button" onClick={() => setInnerOpen(false)}>
          Close inner
        </button>
      </SideDrawer>
    </ThemeProvider>
  );
}

describe("SideDrawer (OME-1755)", () => {
  it("exports standard DS widths (480 / 640 / 960)", () => {
    expect(SIDE_DRAWER_WIDTHS).toEqual({ sm: 480, md: 640, lg: 960 });
  });

  it.each([
    ["sm", "480px"],
    ["md", "640px"],
    ["lg", "960px"],
  ])(
    "renders size=%s at %s clamped to 100vw (fits 390px viewport cleanly)",
    (size, expectedWidth) => {
      renderDrawer({ size });
      const paper = document.querySelector(".MuiDrawer-paper");
      expect(paper).toBeTruthy();
      const styles = window.getComputedStyle(paper);
      expect(styles.width).toBe(expectedWidth);
      expect(styles.maxWidth).toBe("100vw");
      expect(screen.getByText("Drawer body")).toBeInTheDocument();
    },
  );

  it("invokes onClose on Escape key", () => {
    const onClose = vi.fn();
    renderDrawer({ onClose });
    const presentation = document.querySelector(".MuiDrawer-root");
    fireEvent.keyDown(presentation, { key: "Escape", code: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("gives the focus back to the drawer it covered, once that one shows again", async () => {
    // As in a browser: what is hidden takes no focus.
    const { focus } = HTMLElement.prototype;
    const taking = vi
      .spyOn(HTMLElement.prototype, "focus")
      .mockImplementation(function take(...options) {
        if (window.getComputedStyle(this).visibility === "hidden") return;
        focus.apply(this, options);
      });
    try {
      const Two = () => {
        const [inner, setInner] = useState(false);
        return (
          <ThemeProvider theme={theme}>
            <SideDrawer open variant="persistent">
              <button type="button" onClick={() => setInner(true)}>
                Open trace
              </button>
            </SideDrawer>
            <SideDrawer open={inner} variant="persistent">
              <button type="button" onClick={() => setInner(false)}>
                Close trace
              </button>
            </SideDrawer>
          </ThemeProvider>
        );
      };
      render(<Two />);
      const opener = screen.getByText("Open trace");
      opener.focus();
      fireEvent.click(opener);
      expect(opener).not.toBeVisible();
      const close = screen.getByText("Close trace");
      close.focus();
      fireEvent.click(close);
      await waitFor(() => expect(opener).toHaveFocus());
    } finally {
      taking.mockRestore();
    }
  });

  it("restores focus to the opener element when a nested drawer closes", () => {
    render(<NestedDrawerHarness />);

    const openOuter = screen.getByRole("button", { name: "Open outer" });
    openOuter.focus();
    fireEvent.click(openOuter);

    const openInner = screen.getByRole("button", { name: "Open inner" });
    openInner.focus();
    expect(openInner).toHaveFocus();
    fireEvent.click(openInner);

    const closeInner = screen.getByRole("button", { name: "Close inner" });
    fireEvent.click(closeInner);

    expect(openInner).toHaveFocus();

    fireEvent.click(screen.getByRole("button", { name: "Close outer" }));
    expect(openOuter).toHaveFocus();
  });
});
