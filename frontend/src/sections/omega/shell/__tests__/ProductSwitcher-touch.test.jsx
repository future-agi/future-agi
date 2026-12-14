import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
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

function renderRow() {
  const theme = createTheme({ palette: palette("light"), typography });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <NavBrandRow showCollapse={false} />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

// Every stylesheet rule that targets one of the element's emotion classes,
// media rules included (jsdom does not apply :hover or media queries).
function rulesOf(el) {
  const classes = [...el.classList].filter((c) => c.startsWith("css-"));
  return [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .map((rule) => rule.cssText)
    .filter((text) => classes.some((c) => text.includes(`.${c}`)));
}

afterEach(() => {
  resetHostPathForTests();
  vi.restoreAllMocks();
});

describe("product switcher on touch and narrow screens", () => {
  it("paints the hover background only on devices that can hover", () => {
    renderRow();
    const rules = rulesOf(
      screen.getByRole("button", { name: /Switch product/ }),
    );
    const hoverRules = rules.filter((r) => /:hover/.test(r));
    expect(hoverRules.length).toBeGreaterThan(0);
    hoverRules.forEach((r) => expect(r).toMatch(/^@media \(hover: hover\)/));
  });

  it("insets the brand row from the drawer edges on narrow screens", () => {
    renderRow();
    const rules = rulesOf(
      screen.getByRole("button", { name: /Switch product/ }),
    ).filter((r) => /^@media \(max-width/.test(r));
    const css = rules.join("\n");
    expect(css).toMatch(/margin-left: 12px/);
    expect(css).toMatch(/margin-top: 8px/);
  });

  it("opens the menu under the brand row, inside the drawer gutters", async () => {
    renderRow();
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    const row = screen.getByTestId("omega-nav-brand-row");
    const rect = (r) => () => ({ ...r, toJSON: () => r });
    row.getBoundingClientRect = rect({
      top: 8,
      left: 0,
      right: 200,
      bottom: 48,
      width: 200,
      height: 40,
      x: 0,
      y: 8,
    });
    await userEvent.click(trigger);
    const paper = screen.getByRole("menu", { name: "Products" }).parentElement;
    const css = rulesOf(paper).join("\n");
    // Never wider than the drawer minus its 8 px gutters (200 - 16).
    expect(css).toMatch(/max-width: calc\(100vw - 48px\)/);
    expect(css).toMatch(/width: 184px|max-width: 184px/);
  });

  it("marks selection with a fill and a check, and focus with an outline", async () => {
    renderRow();
    await userEvent.click(
      screen.getByRole("button", { name: /Switch product/ }),
    );
    const option = screen.getByTestId("omega-product-option-future-agi");
    const css = rulesOf(option).join("\n");
    expect(css).toMatch(/Mui-selected[^{]*\{[^}]*background-color/);
    // Outline belongs to keyboard focus only.
    expect(css).toMatch(/Mui-focusVisible[^{]*\{[^}]*outline: 2px solid/);
    expect(css).not.toMatch(/Mui-selected[^{]*\{[^}]*outline: [^n]/);
    expect(option.querySelector('[data-omega-icon="check"]')).not.toBeNull();
  });

  it("turns the caret over while the menu is open", async () => {
    renderRow();
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    const caret = () =>
      trigger.querySelector('[data-omega-icon="chevronDown"]');
    expect(caret()).not.toBeNull();
    expect(getComputedStyle(caret()).transform).not.toMatch(/rotate/);
    await userEvent.click(trigger);
    expect(getComputedStyle(caret()).transform).toBe("rotate(180deg)");
    const css = rulesOf(caret()).join("\n");
    expect(css).toMatch(
      /@media \(prefers-reduced-motion: reduce\)[^{]*\{[^}]*\{[^}]*transition: none/,
    );
  });
});
