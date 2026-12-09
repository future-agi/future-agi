// INT12: a toast never sits on the Ask AI button, from its first frame. The
// toast lane is raised by the button's footprint (--fa-fab-gutter on <body>,
// 56 px while the button shows) as well as by a bottom bar, so it no longer
// waits for a measurement to clear the button.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";

import SnackbarProvider from "../snackbar-provider";

vi.mock("notistack", async () => {
  const { Fragment, createElement, forwardRef } = await import("react");
  return {
    closeSnackbar: () => {},
    SnackbarProvider: ({ children }) => createElement(Fragment, null, children),
    MaterialDesignContent: forwardRef(function ContentStub(_props, ref) {
      return createElement("div", { ref });
    }),
  };
});
vi.mock("../../settings", () => ({
  useSettingsContext: () => ({ themeDirection: "ltr" }),
}));
vi.mock("../../iconify", () => ({ default: () => null }));

const styleText = () =>
  Array.from(document.querySelectorAll("style"))
    .map((s) => s.textContent)
    .join("\n");

afterEach(cleanup);

describe("toasts sit above the Ask AI button", () => {
  it("raises every toast container by the button's footprint", () => {
    render(
      <SnackbarProvider>
        <span>page</span>
      </SnackbarProvider>,
    );
    const rule = styleText().match(
      /\.notistack-SnackbarContainer\{[^}]*margin-bottom:([^;}]*)/,
    );
    expect(rule).not.toBeNull();
    expect(rule[1]).toContain("--fa-fab-gutter");
    expect(rule[1]).toContain("--fa-toast-offset");
  });
});
