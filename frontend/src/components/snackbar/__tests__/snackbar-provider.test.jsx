import React from "react";
import Fade from "@mui/material/Fade";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render } from "@testing-library/react";

import SnackbarProvider from "../snackbar-provider";

// Toasts sit on the right (bottom-right of the page content),
// as in production. notistack is stubbed so the test reads the props the
// provider gives it; the provider's own GlobalStyles still render.
const seen = vi.hoisted(() => ({ props: null }));

vi.mock("notistack", async () => {
  const { Component, Fragment, createElement, forwardRef } = await import(
    "react"
  );
  class NotistackStub extends Component {
    render() {
      seen.props = this.props;
      return createElement(Fragment, null, seen.props.children);
    }
  }
  return {
    closeSnackbar: () => {},
    SnackbarProvider: NotistackStub,
    MaterialDesignContent: forwardRef(function ContentStub(_props, ref) {
      return createElement("div", { ref });
    }),
  };
});
vi.mock("../../settings", () => ({
  useSettingsContext: () => ({ themeDirection: "ltr" }),
}));
vi.mock("../../iconify", () => ({ default: () => null }));

describe("toast provider (toasts on the right)", () => {
  it("anchors toasts bottom-right; max 2, dedupe and 4 s unchanged", () => {
    render(
      <SnackbarProvider>
        <span>page</span>
      </SnackbarProvider>,
    );
    expect(seen.props.anchorOrigin).toEqual({
      vertical: "bottom",
      horizontal: "right",
    });
    // The measured placement styles the bottom-right container; the phone
    // container has its own class.
    expect(seen.props.classes).toEqual({
      containerAnchorOriginBottomRight: "fa-toasts",
      containerAnchorOriginTopCenter: "fa-toasts-phone",
    });
    expect(seen.props.TransitionComponent).toBe(Fade);
    expect(seen.props.TransitionProps).toBeUndefined();
    expect(seen.props.maxSnack).toBe(2);
    expect(seen.props.preventDuplicate).toBe(true);
    expect(seen.props.autoHideDuration).toBe(4000);
  });

  it("places the container by the measured right inset, not a left one", () => {
    render(
      <SnackbarProvider>
        <span>page</span>
      </SnackbarProvider>,
    );
    const css = Array.from(document.querySelectorAll("style"))
      .map((s) => s.textContent)
      .join("\n");
    expect(css).toContain("--fa-toast-right");
    expect(css).not.toContain("--fa-toast-left");
  });
});

// On a phone the stack is centered. It starts below the header and can move
// above page controls without sliding across them.
describe("toast provider on a phone", () => {
  const DESKTOP_WIDTH = window.innerWidth;
  const setWidth = (w) =>
    Object.defineProperty(window, "innerWidth", {
      configurable: true,
      writable: true,
      value: w,
    });
  const renderProvider = () =>
    render(
      <SnackbarProvider>
        <span>page</span>
      </SnackbarProvider>,
    );
  afterEach(() => {
    cleanup();
    setWidth(DESKTOP_WIDTH);
  });

  it("anchors toasts at the top centre at 390 px, fading in place", () => {
    setWidth(390);
    renderProvider();
    expect(seen.props.anchorOrigin).toEqual({
      vertical: "top",
      horizontal: "center",
    });
    expect(seen.props.anchorOrigin).not.toEqual({
      vertical: "bottom",
      horizontal: "right",
    });
    expect(seen.props.classes.containerAnchorOriginTopCenter).toBe(
      "fa-toasts-phone",
    );
    expect(seen.props.TransitionComponent).toBe(Fade);
    expect(seen.props.TransitionProps).toBeUndefined();
  });

  it("moves to the top centre when the window narrows to a phone, and back at 1440 px", () => {
    setWidth(1440);
    renderProvider();
    expect(seen.props.anchorOrigin).toEqual({
      vertical: "bottom",
      horizontal: "right",
    });
    act(() => {
      setWidth(390);
      window.dispatchEvent(new Event("resize"));
    });
    expect(seen.props.anchorOrigin).toEqual({
      vertical: "top",
      horizontal: "center",
    });
    act(() => {
      setWidth(1440);
      window.dispatchEvent(new Event("resize"));
    });
    expect(seen.props.anchorOrigin).toEqual({
      vertical: "bottom",
      horizontal: "right",
    });
  });

  it("defaults to 8 px below the 48 px phone header plus the safe area", () => {
    setWidth(390);
    renderProvider();
    const css = Array.from(document.querySelectorAll("style"))
      .map((s) => s.textContent)
      .join("\n");
    expect(css).toMatch(
      /\.fa-toasts-phone\{[^}]*top:\s*var\(--fa-toast-phone-top,\s*calc\(env\(safe-area-inset-top,\s*0px\)\s*\+\s*56px\)\)\s*!important/,
    );
  });

  it("paints the phone toasts above dialogs, at most two lines with the close button beside them", () => {
    setWidth(390);
    renderProvider();
    const css = Array.from(document.querySelectorAll("style"))
      .map((s) => s.textContent)
      .join("\n");
    const z = css.match(
      /\.fa-toasts-phone\{[^}]*z-index:\s*(\d+)\s*!important/,
    );
    expect(z).not.toBeNull();
    expect(Number(z[1])).toBeGreaterThan(9999);
    expect(css).toMatch(
      /\.fa-toasts-phone \.notistack-MuiContent\{[^}]*flex-wrap:\s*nowrap\s*!important/,
    );
    expect(css).toMatch(
      /\.fa-toasts-phone \.notistack-MuiContent\{[^}]*--fa-toast-lines:\s*2/,
    );
    // A URL toast stays one line with an ellipsis, and the message box can
    // shrink so the close button stays beside it.
    expect(css).toMatch(
      /\.fa-toasts-phone \[data-toast-url\][^{]*\{[^}]*white-space:\s*nowrap\s*!important/,
    );
    expect(css).toMatch(
      /\.fa-toasts-phone #notistack-snackbar\{[^}]*min-width:\s*0/,
    );
  });
});
