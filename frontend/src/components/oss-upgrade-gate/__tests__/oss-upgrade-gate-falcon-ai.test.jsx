import React from "react";
import PropTypes from "prop-types";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";

vi.mock("src/components/iconify", () => {
  const Icon = ({ icon }) => <span data-testid="icon" data-icon={icon} />;
  Icon.propTypes = { icon: PropTypes.string };
  return { default: Icon };
});

import OSSUpgradeGate from "../oss-upgrade-gate";
import { FEATURES } from "../constants";
import constantsSource from "../constants.js?raw";

describe("the Falcon AI upgrade gate", () => {
  // A screenshot of the assistant shows invented conversations and dates.
  it("has no preview screenshot in its config", () => {
    expect(FEATURES.falconAI.image).toBeUndefined();
    expect(FEATURES.falconAI.imageDark).toBeUndefined();
    const source = constantsSource;
    expect(source).not.toMatch(/falcon_ai_(light|dark)\.png/);
  });

  it.each(["light", "dark"])(
    "renders the card over a neutral backdrop, without an image (%s)",
    (mode) => {
      const { container } = render(
        <ThemeProvider theme={createTheme({ palette: palette(mode) })}>
          <MemoryRouter>
            <OSSUpgradeGate feature="falconAI" />
          </MemoryRouter>
        </ThemeProvider>,
      );
      expect(container.querySelectorAll("img")).toHaveLength(0);
      expect(screen.getByText(FEATURES.falconAI.title)).toBeTruthy();
    },
  );
});
