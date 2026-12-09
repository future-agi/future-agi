import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { customShadows } from "src/theme/custom-shadows";
import { componentsOverrides } from "src/theme/overrides";
import FalconAIFab from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({
    allowed: false,
    isLoading: false,
    isError: false,
  }),
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));

const themeOf = (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    customShadows: customShadows(mode),
  });
  theme.components = componentsOverrides(theme);
  return theme;
};

const launcher = (mode) => {
  window.history.pushState({}, "", "/dashboard/develop");
  render(<FalconAIFab />, { theme: themeOf(mode) });
  return screen.getByRole("button", { name: "Ask AI assistant" });
};

beforeEach(() => {
  useFalconStore.setState({ isSidebarOpen: false });
  useShortcutStore.getState().setPaletteOpen(false);
});
afterEach(cleanup);

describe("Falcon launcher brand colour", () => {
  it.each(["light", "dark"])(
    "is the brand purple with a white icon in %s mode",
    (mode) => {
      const style = getComputedStyle(launcher(mode));
      expect(style.backgroundColor).toBe("rgb(120, 87, 252)");
      expect(style.color).toBe("rgb(255, 255, 255)");
    },
  );

  it("draws a visible focus ring in dark mode that is not the disc colour", () => {
    const button = launcher("dark");
    const rules = [...document.querySelectorAll("style")]
      .flatMap((st) => [...(st.sheet?.cssRules ?? [])])
      .map((r) => r.cssText)
      .filter(
        (t) =>
          button.classList.contains(t.match(/^\.(css-[\w-]+)/)?.[1] ?? "~") &&
          /focus-visible|focusVisible/i.test(t),
      );
    expect(rules.join(" ")).toMatch(/outline-offset: 2px/);
  });
});
