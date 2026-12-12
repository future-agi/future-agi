import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import NavBrandRow from "../NavBrandRow";
import { resetHostPathForTests } from "../products";
import { installNoMatchMedia } from "./test-providers";

// ProductSwitcher reads useMediaQuery; vi.restoreAllMocks() below strips the
// setupTests matchMedia stub, so each test gets a plain one.
beforeEach(installNoMatchMedia);

vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeLayout: "vertical", onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useCapabilities: () => ({
    data: { features: {} },
    isLoading: false,
    isError: false,
  }),
}));

function buildTheme(mode) {
  return createTheme({ palette: palette(mode), typography });
}

function renderRow(mode = "light") {
  const theme = buildTheme(mode);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <NavBrandRow />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return theme;
}

function channel(hex) {
  const v = parseInt(hex, 16) / 255;
  return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
}
function luminance(color) {
  const full = color.replace("#", "").slice(0, 6);
  const [r, g, b] = [0, 2, 4].map((i) => channel(full.slice(i, i + 2)));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a, b) {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}
function toHex(rgb) {
  const m = rgb.match(/\d+/g).map(Number);
  return `#${m
    .slice(0, 3)
    .map((n) => n.toString(16).padStart(2, "0"))
    .join("")}`;
}
// Every stylesheet rule that targets one of the element's emotion classes,
// pseudo-classes included (jsdom does not apply :hover or :active).
function rulesOf(el) {
  const classes = [...el.classList].filter((c) => c.startsWith("css-"));
  return [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .map((rule) => rule.cssText)
    .filter((text) => classes.some((c) => text.includes(`.${c}`)))
    .join("\n");
}

afterEach(() => {
  resetHostPathForTests();
  vi.restoreAllMocks();
});

describe("brand row product switcher reads as a control", () => {
  it("is one named button that reports whether its menu is open", async () => {
    renderRow();
    const row = screen.getByTestId("omega-nav-brand-row");
    const buttons = within(row).getAllByRole("button", {
      name: /Switch product/,
    });
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveAttribute("aria-haspopup", "menu");
    expect(buttons[0]).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(buttons[0]);
    expect(buttons[0]).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("menu", { name: "Products" })).toBeInTheDocument();
  });

  it("has hover, pressed and open backgrounds and a visible focus ring", () => {
    renderRow();
    const css = rulesOf(screen.getByRole("button", { name: /Switch product/ }));
    expect(css).toMatch(/:hover[^{]*\{[^}]*background-color/);
    expect(css).toMatch(/:active[^{]*\{[^}]*background-color/);
    expect(css).toMatch(
      /aria-expanded=['"]true['"][^{]*\{[^}]*background-color/,
    );
    expect(css).toMatch(/Mui-focusVisible[^{]*\{[^}]*outline: 2px solid/);
  });

  it.each(["light", "dark"])(
    "draws a 20 px caret with 4.5:1 contrast in %s theme",
    (mode) => {
      const theme = renderRow(mode);
      const caret = screen
        .getByRole("button", { name: /Switch product/ })
        .querySelector('[data-omega-icon="chevronDown"]');
      expect(getComputedStyle(caret).width).toBe("20px");
      expect(getComputedStyle(caret).height).toBe("20px");
      const color = toHex(getComputedStyle(caret).backgroundColor);
      expect(contrast(color, theme.palette.background.paper)).toBeGreaterThan(
        4.5,
      );
    },
  );

  it("keeps 8 px between the switcher and the collapse button, and a 32 px switcher", () => {
    renderRow();
    const row = screen.getByTestId("omega-nav-brand-row");
    expect(parseFloat(getComputedStyle(row).columnGap)).toBeGreaterThanOrEqual(
      8,
    );
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    expect(
      parseFloat(getComputedStyle(trigger).minHeight),
    ).toBeGreaterThanOrEqual(32);
    // The collapse button is a stock icon button (25 px icon, 8 px padding):
    // 41 px, so only its presence is pinned here.
    expect(
      screen.getByRole("button", { name: "Collapse sidebar" }),
    ).toBeInTheDocument();
  });
});
