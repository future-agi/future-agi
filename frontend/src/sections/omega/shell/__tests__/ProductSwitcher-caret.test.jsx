import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ProductSwitcher from "../ProductSwitcher";
import { resetHostPathForTests } from "../products";
import { installNoMatchMedia } from "./test-providers";

// ProductSwitcher reads useMediaQuery; vi.restoreAllMocks() below strips the
// setupTests matchMedia stub, so each test gets a plain one.
beforeEach(installNoMatchMedia);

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

function renderSwitcher(mode = "light") {
  const theme = buildTheme(mode);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <ProductSwitcher />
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
  const hex = color.replace("#", "");
  const full =
    hex.length === 3
      ? hex
          .split("")
          .map((c) => c + c)
          .join("")
      : hex.slice(0, 6);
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

describe("product switcher caret", () => {
  afterEach(() => {
    resetHostPathForTests();
    vi.restoreAllMocks();
  });

  it.each(["light", "dark"])(
    "draws the caret with readable contrast in %s theme",
    (mode) => {
      const theme = renderSwitcher(mode);
      const trigger = screen.getByRole("button", { name: /Switch product/ });
      const caret = trigger.querySelector('[data-omega-icon="chevronDown"]');
      expect(caret).not.toBeNull();
      const color = toHex(getComputedStyle(caret).backgroundColor);
      // Icon glyphs need 3:1 against the surface they sit on (WCAG 1.4.11).
      expect(contrast(color, theme.palette.background.paper)).toBeGreaterThan(
        3,
      );
    },
  );
});
