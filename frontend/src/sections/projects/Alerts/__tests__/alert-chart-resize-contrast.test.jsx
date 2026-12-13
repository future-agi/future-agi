import React, { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { createTheme, getContrastRatio } from "@mui/material/styles";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import AlertsChart from "../components/AlertsChart";

// The chart resize controls under the Create alert preview (the chevron
// toggle and the grip) are non-text controls: their icon and their outline
// must read at 3:1 or better against the surface they sit on, in both
// themes. text.disabled left the icons at about 2.56:1.

vi.mock("src/components/svg-color", () => ({ default: () => null }));
// Render the icon as a styled span so its resolved colour can be read.
vi.mock("src/components/iconify", async () => {
  const { Box } = await import("@mui/material");
  return {
    // eslint-disable-next-line react/prop-types
    default: ({ icon, sx }) => (
      <Box component="span" data-testid={`icon-${icon}`} sx={sx} />
    ),
  };
});
vi.mock("react-apexcharts", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ className, id }) => <div className={className} id={id} />,
}));

// The app's theme, built as theme/index.jsx builds it.
const appTheme = (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    typography,
    customShadows: customShadows(mode),
    shape: dsShape,
  });
  theme.components = componentsOverrides(theme);
  return theme;
};

const rgb = (hex) =>
  `rgb(${hex
    .slice(1)
    .match(/../g)
    .map((v) => parseInt(v, 16))
    .join(", ")})`;

const setWidth = (width) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: width < 600 && /max-width:\s*599\.95px/.test(query),
    media: query,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }));
};

function WizardChart() {
  const [strip, setStrip] = useState(null);
  return (
    <>
      <div ref={setStrip} data-testid="strip" />
      {strip && (
        <AlertsChart series={[]} options={{}} controlsContainer={strip} />
      )}
    </>
  );
}

afterEach(() => {
  cleanup();
  window.matchMedia.mockReset();
});

const expectReadable = (control, iconName) => {
  const style = getComputedStyle(control);
  const surface = style.backgroundColor;
  expect(surface).not.toBe("");
  const icon = within(control).getByTestId(iconName);
  expect(
    getContrastRatio(getComputedStyle(icon).color, surface),
  ).toBeGreaterThanOrEqual(3);
  expect(
    getContrastRatio(style.borderTopColor, surface),
  ).toBeGreaterThanOrEqual(3);
};

describe("Alert chart resize controls contrast", () => {
  it.each(["light", "dark"])(
    "the toggle and the grip read at 3:1 or better in %s on a phone",
    async (mode) => {
      setWidth(390);
      const theme = appTheme(mode);
      render(<WizardChart />, { theme });
      const strip = screen.getByTestId("strip");
      const toggle = await within(strip).findByRole("button", {
        name: "Toggle chart height",
      });
      const grip = within(strip).getByRole("slider", { name: "Chart height" });
      // The controls are painted on the drawer's paper surface.
      expect(getComputedStyle(toggle).backgroundColor).toBe(
        rgb(theme.palette.background.paper),
      );
      expectReadable(toggle, "icon-solar:chevrons-down-up-linear");
      expectReadable(grip, "icon-solar:grip-horizontal-linear");
    },
  );

  it.each(["light", "dark"])(
    "the toggle reads at 3:1 or better in %s on desktop",
    (mode) => {
      setWidth(1440);
      render(<AlertsChart series={[]} options={{}} />, {
        theme: appTheme(mode),
      });
      const toggle = screen.getByRole("button", {
        name: "Toggle chart height",
      });
      expectReadable(toggle, "icon-solar:chevrons-down-up-linear");
    },
  );
});
