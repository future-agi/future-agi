import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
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

  describe("where the opener can't take the focus at once", () => {
    // As in a browser: what is hidden takes no focus.
    const { focus } = HTMLElement.prototype;
    let taking;
    const hide = (element) => {
      element.style.visibility = "hidden";
    };
    beforeEach(() => {
      vi.useFakeTimers();
      taking = vi
        .spyOn(HTMLElement.prototype, "focus")
        .mockImplementation(function take(...options) {
          if (window.getComputedStyle(this).visibility === "hidden") return;
          focus.apply(this, options);
        });
    });
    afterEach(() => {
      taking.mockRestore();
      vi.useRealTimers();
    });
    const wait = (ms) => act(() => vi.advanceTimersByTime(ms));

    // The drawer is open and has the focus; what it was opened from is hidden.
    const opened = (props = {}) => {
      const page = (open, name = "opener") => (
        <ThemeProvider theme={theme}>
          <button type="button" key={name}>
            Open trace
          </button>
          <button type="button">Elsewhere</button>
          <SideDrawer open={open} variant="persistent" {...props}>
            <button type="button">In the trace</button>
          </SideDrawer>
        </ThemeProvider>
      );
      const view = render(page(false));
      act(() => screen.getByText("Open trace").focus());
      view.rerender(page(true));
      act(() => screen.getByText("In the trace").focus());
      hide(screen.getByText("Open trace"));
      return {
        opener: () => screen.getByText("Open trace"),
        close: (name) => view.rerender(page(false, name)),
      };
    };

    it("gives it the focus as soon as it shows, however many looks later", () => {
      const { opener, close } = opened();
      close();
      wait(400);
      expect(opener()).not.toHaveFocus();
      opener().style.visibility = "";
      wait(60);
      expect(opener()).toHaveFocus();
      // It loses it again, as when it is hidden for one more moment.
      act(() => opener().blur());
      wait(60);
      expect(opener()).toHaveFocus();
    });

    it("takes it from nobody who went elsewhere meanwhile", () => {
      const { opener, close } = opened();
      close();
      wait(100);
      const other = screen.getByText("Elsewhere");
      act(() => other.focus());
      opener().style.visibility = "";
      wait(2000);
      expect(other).toHaveFocus();
    });

    it("leaves it alone after a press of the mouse", () => {
      const { opener, close } = opened();
      close();
      wait(100);
      fireEvent.pointerDown(document.body);
      act(() => document.activeElement.blur());
      opener().style.visibility = "";
      wait(2000);
      expect(document.body).toHaveFocus();
    });

    it("gives it to what stands for the opener once that one is gone", () => {
      const focusBack = () => screen.getByText("Open trace");
      const { opener, close } = opened({ focusBack });
      const old = opener();
      close("drawn anew");
      expect(old).not.toBeInTheDocument();
      wait(60);
      expect(opener()).toHaveFocus();
    });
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
