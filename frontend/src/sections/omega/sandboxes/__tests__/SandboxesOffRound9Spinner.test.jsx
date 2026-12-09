import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { SnackbarProvider } from "notistack";
import { describe, expect, it } from "vitest";

import { SettingsContext } from "src/components/settings/context/settings-context";
import ThemeProvider from "src/theme";

import { CheckAgain } from "../components/OffActions";

// Round 9: in a real browser (Chromium) the r8 busy spinner computed a
// different colour from the busy button's label and its box was not 16 x 16
// (MUI turns the spinner's root, so its box swings past 16px). The browser
// harness (R8B-SPINNER-STABLE-COLOUR, -BOX, -STILL) measures it; here jsdom
// pins the structure that makes it so: the arrow and the spinner take the
// label's colour by inheriting it (one value, no colour of their own), and
// the ring turns inside a still 16 x 16 root.

function renderCheckAgain(mode) {
  const settings = {
    themeMode: mode,
    themeDirection: "ltr",
    themeContrast: "default",
    themeLayout: "vertical",
    themeStretch: false,
    onUpdate: () => {},
  };
  return render(
    <SettingsContext.Provider value={settings}>
      <ThemeProvider>
        <SnackbarProvider>
          <CheckAgain
            onCheckAgain={() => new Promise(() => {})}
            onChecking={() => {}}
            onChecked={() => {}}
          />
        </SnackbarProvider>
      </ThemeProvider>
    </SettingsContext.Provider>,
  );
}

/** jsdom leaves an inherited colour as "inherit": no colour of its own. */
const inherits = (element) => getComputedStyle(element).color === "inherit";

/** Every element from `element` up to (not including) `top` inherits. */
function inheritsUpTo(element, top) {
  for (let node = element; node && node !== top; node = node.parentElement) {
    if (!inherits(node)) return false;
  }
  return true;
}

async function busy(mode) {
  renderCheckAgain(mode);
  const button = screen.getByRole("button", { name: "Check again" });
  fireEvent.click(button);
  const spinner = await screen.findByRole("progressbar");
  return { button, spinner };
}

describe("R9: Check again's icon and busy spinner", () => {
  for (const mode of ["light", "dark"]) {
    it(`R9-SPIN-1 (${mode}): the idle arrow is the label's colour (it inherits the button's)`, () => {
      renderCheckAgain(mode);
      const button = screen.getByRole("button", { name: "Check again" });
      const arrow = button.querySelector(".MuiButton-startIcon svg");
      expect(arrow).toBeTruthy();
      expect(getComputedStyle(button).color).toMatch(/^rgb/);
      expect(inheritsUpTo(arrow, button)).toBe(true);
    });

    it(`R9-SPIN-2 (${mode}): busy, the spinner's root, svg and ring take the label's colour from the button`, async () => {
      const { button, spinner } = await busy(mode);
      expect(button).toBeDisabled();
      expect(getComputedStyle(button).color).toMatch(/^rgb/);
      const svg = spinner.querySelector("svg");
      expect(inheritsUpTo(svg, button)).toBe(true);
      expect(getComputedStyle(spinner.querySelector("circle")).stroke).toBe(
        "currentColor",
      );
    });

    it(`R9-SPIN-3 (${mode}): busy, the spinner's root is a still 16 x 16 box and its ring turns inside it`, async () => {
      const { spinner } = await busy(mode);
      expect(spinner.style.width).toBe("16px");
      expect(spinner.style.height).toBe("16px");
      // The root does not turn: a turning box is wider than 16px at most
      // angles.
      expect(getComputedStyle(spinner).animation).toBe("none");
      // The ring turns about its own centre.
      const circle = getComputedStyle(spinner.querySelector("circle"));
      expect(circle.animation).toMatch(/linear infinite/);
      expect(circle.transformBox).toBe("fill-box");
      expect(circle.transformOrigin).toBe("center");
      // In the icon's own centred 16px slot.
      const slot = getComputedStyle(spinner.parentElement);
      expect(slot.width).toBe("16px");
      expect(slot.height).toBe("16px");
      expect(slot.alignItems).toBe("center");
      expect(slot.justifyContent).toBe("center");
    });
  }
});
