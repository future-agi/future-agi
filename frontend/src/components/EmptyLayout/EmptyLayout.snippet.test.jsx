import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import { QUICKSTART_DATASET } from "src/components/empty-state/quickstarts";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const theme = createTheme({ palette: palette("light"), typography });
afterEach(cleanup);

const mount = () =>
  render(
    <ThemeProvider theme={theme}>
      <EmptyLayout
        title="Add your first dataset"
        quickstart={QUICKSTART_DATASET}
      />
    </ThemeProvider>,
  );

describe("the empty-state code snippet", () => {
  const allCss = () =>
    [...document.styleSheets]
      .flatMap((sheet) => [...sheet.cssRules])
      .map((rule) => rule.cssText)
      .join("\n");

  it("keeps every line whole and scrolls sideways at md and up", () => {
    mount();
    const pre = screen.getByText(/FI_API_KEY/, { selector: "pre" });
    const style = getComputedStyle(pre);
    expect(style.whiteSpace).toBe("pre");
    expect(style.overflowX).toBe("auto");
    expect(allCss()).toMatch(
      /@media[^{]*min-width:\s*900px[^{]*\{[^}]*white-space:\s*pre;[^}]*overflow-wrap:\s*normal/,
    );
  });

  it("wraps long code lines inside the box on a phone and keeps the indentation", () => {
    mount();
    const css = allCss();
    expect(css).toMatch(
      /@media[^{]*min-width:\s*0px[^{]*\{[^}]*white-space:\s*pre-wrap[^}]*\}/,
    );
    expect(css).toMatch(
      /@media[^{]*min-width:\s*0px[^{]*\{[^}]*overflow-wrap:\s*anywhere/,
    );
  });

  it("hides the right-edge fade on a phone, where lines wrap", () => {
    mount();
    expect(screen.getByTestId("snippet-fade")).toBeInTheDocument();
    expect(allCss()).toMatch(
      /@media[^{]*min-width:\s*0px[^{]*\{[^}]*display:\s*none/,
    );
  });

  it("shows a fade at the edge so a cut line reads as scrollable", () => {
    mount();
    expect(screen.getByTestId("snippet-fade")).toBeInTheDocument();
  });

  it("has a normal-sized Copy button with a tooltip name", () => {
    mount();
    const copy = screen.getByRole("button", { name: "Copy code" });
    expect(copy.className).toContain("MuiIconButton-sizeMedium");
  });

  it("shows a scrollbar that is always visible, not an overlay that hides at rest", () => {
    mount();
    const pre = screen.getByText(/FI_API_KEY/, { selector: "pre" });
    expect(pre.getAttribute("class")).toMatch(/css-/);
    const sheet = [...document.styleSheets]
      .flatMap((s) => [...s.cssRules])
      .map((r) => r.cssText)
      .join("\n");
    expect(sheet).toMatch(/::-webkit-scrollbar\s*\{[^}]*height:\s*10px/);
    expect(getComputedStyle(pre).scrollbarWidth).toBe("auto");
  });

  it("says Scroll → only when a line is wider than the block", () => {
    const sw = vi.spyOn(HTMLElement.prototype, "scrollWidth", "get");
    const cw = vi.spyOn(HTMLElement.prototype, "clientWidth", "get");
    sw.mockReturnValue(400);
    cw.mockReturnValue(300);
    const first = mount();
    expect(screen.getByTestId("snippet-scroll-hint")).toHaveTextContent(
      "Scroll →",
    );
    first.unmount();
    sw.mockReturnValue(300);
    mount();
    expect(screen.queryByTestId("snippet-scroll-hint")).toBeNull();
    sw.mockRestore();
    cw.mockRestore();
  });

  it("fades the right edge by 40 px so a cut line reads as continuing", () => {
    mount();
    expect(screen.getByTestId("snippet-fade")).toHaveStyle({ width: "40px" });
  });

  it("caps the card at about 320 px on a desktop and shows a bottom fade when it is taller", () => {
    const sh = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get");
    const ch = vi.spyOn(HTMLElement.prototype, "clientHeight", "get");
    sh.mockReturnValue(600);
    ch.mockReturnValue(320);
    mount();
    const pre = screen.getByText(/FI_API_KEY/, { selector: "pre" });
    expect(pre.getAttribute("class")).toBeTruthy();
    const css = [...document.styleSheets]
      .flatMap((s) => [...s.cssRules])
      .map((r) => r.cssText)
      .join("\n");
    expect(css).toMatch(
      /@media[^{]*min-width:\s*900px[^{]*\{[^}]*max-height:\s*320px/,
    );
    expect(screen.getByTestId("snippet-fade-bottom")).toBeInTheDocument();
    sh.mockRestore();
    ch.mockRestore();
  });

  it("has no bottom fade when the whole snippet fits", () => {
    mount();
    expect(screen.queryByTestId("snippet-fade-bottom")).toBeNull();
  });

  it("says Scroll ↓ when the block is taller than its box", () => {
    const sh = vi.spyOn(HTMLElement.prototype, "scrollHeight", "get");
    const ch = vi.spyOn(HTMLElement.prototype, "clientHeight", "get");
    sh.mockReturnValue(600);
    ch.mockReturnValue(220);
    mount();
    expect(screen.getByTestId("snippet-scroll-hint")).toHaveTextContent(
      "Scroll ↓",
    );
    sh.mockRestore();
    ch.mockRestore();
  });
});
