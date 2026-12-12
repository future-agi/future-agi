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

describe("product switcher at rest", () => {
  it.each(["light", "dark"])(
    "has a hairline border and a 20 px caret in the primary text colour in %s",
    (mode) => {
      const theme = renderRow(mode);
      const trigger = screen.getByRole("button", { name: /Switch product/ });
      const style = getComputedStyle(trigger);
      expect(style.borderTopWidth).toBe("1px");
      expect(style.borderTopStyle).toBe("solid");
      const caret = trigger.querySelector('[data-omega-icon="chevronDown"]');
      expect(getComputedStyle(caret).width).toBe("20px");
      const hex = theme.palette.text.primary.replace("#", "");
      const rgb = [0, 2, 4].map((k) => parseInt(hex.slice(k, k + 2), 16));
      expect(getComputedStyle(caret).backgroundColor).toBe(
        `rgb(${rgb.join(", ")})`,
      );
    },
  );
});

describe("product switcher pressed state", () => {
  it("fills the whole pill one step darker than hover, and paints no inner span", () => {
    renderRow();
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    const rules = rulesOf(trigger);
    const hover = bgOf(rules, ":hover");
    const pressed = bgOf(rules, ":active");
    expect(hover).not.toBeNull();
    expect(pressed).not.toBeNull();
    expect(alphaOf(pressed)).toBeGreaterThan(alphaOf(hover));
    // Open looks the same as pressed.
    expect(bgOf(rules, "aria-expanded")).toBe(pressed);
    // Inner parts (mark, name, caret) carry no background of their own
    // except the glyph masks, which draw the shape with currentColor.
    for (const child of trigger.children) {
      const own = rulesOf(child).join("\n");
      expect(own).not.toMatch(/:active[^{]*\{[^}]*background-color/);
    }
  });
});

describe("product switcher menu", () => {
  it("lets product descriptions wrap to two lines at 390 px", async () => {
    renderRow();
    await userEvent.click(
      screen.getByRole("button", { name: /Switch product/ }),
    );
    const detail = screen.getByTestId("omega-product-detail-future-agi");
    const style = getComputedStyle(detail);
    expect(style.whiteSpace).not.toBe("nowrap");
    expect(style.textOverflow).not.toBe("ellipsis");
    expect(rulesOf(detail).join("\n")).toMatch(/-webkit-line-clamp: 2/);
  });

  it("opens with Enter, moves with the arrow keys and Escape returns focus", async () => {
    const user = userEvent.setup();
    renderRow();
    const trigger = screen.getByRole("button", { name: /Switch product/ });
    await user.tab();
    expect(trigger).toHaveFocus();
    await user.keyboard("{Enter}");
    const menu = await screen.findByRole("menu", { name: "Products" });
    const items = () => screen.getAllByRole("menuitem");
    await waitFor(() => expect(items()[0]).toHaveFocus());
    await user.keyboard("{ArrowDown}");
    expect(items()[1]).toHaveFocus();
    await user.keyboard("{Escape}");
    await waitFor(() => expect(menu).not.toBeInTheDocument());
    await waitFor(() => expect(trigger).toHaveFocus());
    await user.keyboard(" ");
    expect(await screen.findByRole("menu", { name: "Products" })).toBeVisible();
  });
});
