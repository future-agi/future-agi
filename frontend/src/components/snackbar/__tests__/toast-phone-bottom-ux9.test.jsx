// Phone notifications clear the pending bar and dialog buttons, and fade
// in place under the top safe area.
import React from "react";
import Fade from "@mui/material/Fade";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";

import SnackbarProvider from "../snackbar-provider";
import { toastAnchorFor } from "../toastPlacement";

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

const TOP_CENTRE = { vertical: "top", horizontal: "center" };
const DESKTOP_WIDTH = window.innerWidth;
const setWidth = (w) =>
  Object.defineProperty(window, "innerWidth", {
    configurable: true,
    writable: true,
    value: w,
  });

const styleText = () =>
  Array.from(document.querySelectorAll("style"))
    .map((s) => s.textContent)
    .join("\n");

/** The declarations of every `.fa-toasts-phone{…}` rule (the container). */
const phoneContainerRules = () =>
  [...styleText().matchAll(/\.fa-toasts-phone\{([^}]*)\}/g)].map((m) => m[1]);

afterEach(() => {
  cleanup();
  setWidth(DESKTOP_WIDTH);
});

describe("toasts on a phone open at the top centre", () => {
  it("anchors at the top centre at 390 px", () => {
    expect(toastAnchorFor(390)).toEqual(TOP_CENTRE);
  });

  it("gives the provider the top-centre anchor and its phone class", () => {
    setWidth(390);
    render(
      <SnackbarProvider>
        <span>page</span>
      </SnackbarProvider>,
    );
    expect(seen.props.anchorOrigin).toEqual(TOP_CENTRE);
    expect(seen.props.classes.containerAnchorOriginTopCenter).toBe(
      "fa-toasts-phone",
    );
    expect(seen.props.TransitionComponent).toBe(Fade);
    expect(seen.props.TransitionProps).toBeUndefined();
  });

  it("places the phone lane below the phone header and the top safe area, with no bottom rule", () => {
    setWidth(390);
    render(
      <SnackbarProvider>
        <span>page</span>
      </SnackbarProvider>,
    );
    const rules = phoneContainerRules();
    expect(rules.length).toBeGreaterThan(0);
    const all = rules.join(";");
    expect(all).toMatch(
      /(^|;)\s*top:\s*var\(--fa-toast-phone-top,\s*calc\(env\(safe-area-inset-top,\s*0px\)\s*\+\s*56px\)\)\s*!important/,
    );
    expect(all).not.toMatch(/(^|;)\s*bottom:/);
  });
});
