import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, waitFor } from "@testing-library/react";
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

function renderRow(mode = "light") {
  const theme = createTheme({ palette: palette(mode), typography });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <NavBrandRow showCollapse={false} />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return theme;
}

// Stylesheet rules that target one of the element's emotion classes
// (jsdom does not apply :hover or :active).
function rulesOf(el) {
  const classes = [...el.classList].filter((c) => c.startsWith("css-"));
  return [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .map((rule) => rule.cssText)
    .filter((text) => classes.some((c) => text.includes(`.${c}`)));
}
const bgOf = (rules, pseudo) => {
  const rule = rules.find((r) => r.includes(pseudo));
  return rule?.match(/background-color:\s*([^;]+);/)?.[1] ?? null;
};
const alphaOf = (color) => {
  const m = String(color).match(/rgba?\([^)]*?,\s*([\d.]+)\)/);
  return m ? Number(m[1]) : 1;
};

afterEach(() => {
  resetHostPathForTests();
  vi.restoreAllMocks();
});

const rgbaOf = (color) => {
  const m = String(color).match(/rgba?\(([^)]*)\)/);
  if (!m) return null;
  const [r, g, b, a = "1"] = m[1].split(",").map((v) => parseFloat(v));
  return { r, g, b, a };
};
const hexRgb = (hex) => {
  const h = hex.replace("#", "");
  return {
    r: parseInt(h.slice(0, 2), 16),
    g: parseInt(h.slice(2, 4), 16),
    b: parseInt(h.slice(4, 6), 16),
    a: 1,
  };
};
const over = (fg, bg) => ({
  r: fg.r * fg.a + bg.r * (1 - fg.a),
  g: fg.g * fg.a + bg.g * (1 - fg.a),
  b: fg.b * fg.a + bg.b * (1 - fg.a),
});
const lum = ({ r, g, b }) => {
  const [x, y, z] = [r, g, b].map((v) => {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * x + 0.7152 * y + 0.0722 * z;
};
const ratio = (a, b) => {
  const [hi, lo] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (hi + 0.05) / (lo + 0.05);
};
const colorOf = (rules, pseudo) => {
  const rule = rules.find((r) => r.includes(pseudo));
  return rule?.match(/[^-]color:\s*([^;]+);/)?.[1] ?? null;
};

afterEach(() => {
  resetHostPathForTests();
  vi.restoreAllMocks();
});

describe("product switcher states", () => {
  it("hovers with a visible fill in dark, at least 10% white", () => {
    renderRow("dark");
    const rules = rulesOf(
      screen.getByRole("button", { name: /Switch product/ }),
    );
    expect(alphaOf(bgOf(rules, ":hover"))).toBeGreaterThanOrEqual(0.1);
  });

  it.each(["light", "dark"])(
    "keeps the wordmark at 4.5:1 or more on the pressed and open fill in %s",
    (mode) => {
      const theme = renderRow(mode);
      const trigger = screen.getByRole("button", { name: /Switch product/ });
      const rules = rulesOf(trigger);
      const fill = rgbaOf(bgOf(rules, ":active"));
      const paper = hexRgb(theme.palette.background.paper);
      const wordmark = colorOf(
        rules.filter(
          (r) => /data-wordmark/.test(r) && /(:active|aria-expanded)/.test(r),
        ),
        "data-wordmark",
      );
      expect(wordmark).not.toBeNull();
      const text = wordmark.startsWith("#")
        ? hexRgb(wordmark)
        : rgbaOf(wordmark);
      expect(
        ratio(text, over(fill, { ...paper, a: 1 })),
      ).toBeGreaterThanOrEqual(4.5);
    },
  );

  it("uses the stronger border token at rest in light", () => {
    const theme = renderRow("light");
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    const c = hexRgb(theme.palette.border.strong);
    expect(getComputedStyle(trigger).borderTopColor).toBe(
      `rgb(${c.r}, ${c.g}, ${c.b})`,
    );
  });
});

describe("product switcher press feedback", () => {
  it("has no ripple overlay, so the pressed fill is the only thing under the wordmark", () => {
    renderRow();
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    expect(trigger.querySelector(".MuiTouchRipple-root")).toBeNull();
  });
});

describe("product menu selection and focus", () => {
  it("draws no outline on the selected row after a mouse open", async () => {
    renderRow();
    await userEvent.click(
      screen.getByRole("button", { name: /Switch product/ }),
    );
    const row = await screen.findByTestId("omega-product-option-future-agi");
    expect(row).toHaveAttribute("data-input", "mouse");
    row.classList.add("Mui-focusVisible");
    expect(getComputedStyle(row).outline).not.toMatch(/solid/);
  });

  it("draws the outline on the focused row after a keyboard open", async () => {
    const user = userEvent.setup();
    renderRow();
    await user.tab();
    await user.keyboard("{Enter}");
    const row = await screen.findByTestId("omega-product-option-future-agi");
    expect(row).toHaveAttribute("data-input", "keyboard");
    row.classList.add("Mui-focusVisible");
    expect(getComputedStyle(row).outline).toMatch(/2px solid/);
  });
});
