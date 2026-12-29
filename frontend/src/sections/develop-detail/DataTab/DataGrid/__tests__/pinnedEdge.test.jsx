// At 390 px the pinned Row column must not look like it covers the next
// column: it ends at a divider and a shadow drawn over the scrolled cells,
// in light and dark.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { Box } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { PINNED_EDGE_SELECTOR, pinnedEdgeSx } from "../pinnedEdge";

afterEach(cleanup);

const themeOf = (mode) => createTheme({ palette: palette(mode) });

const mount = (mode, className) =>
  render(
    <ThemeProvider theme={themeOf(mode)}>
      <Box sx={pinnedEdgeSx}>
        <div className={className} data-testid="part" />
      </Box>
    </ThemeProvider>,
  );

describe("pinned Row column edge", () => {
  it.each([
    "ag-pinned-left-header",
    "ag-pinned-left-cols-container",
    "ag-pinned-left-floating-bottom",
  ])("lifts %s over the scrolled cells", (className) => {
    mount("light", className);
    const style = getComputedStyle(screen.getByTestId("part"));
    expect(style.position).toBe("relative");
    expect(style.zIndex).toBe("1");
  });

  it("leaves a hidden pinned container alone", () => {
    mount("light", "ag-pinned-left-cols-container ag-hidden");
    expect(getComputedStyle(screen.getByTestId("part")).zIndex).not.toBe("1");
  });

  it.each(["light", "dark"])(
    "draws a divider and a shadow from the %s theme",
    (mode) => {
      const theme = themeOf(mode);
      const edge = pinnedEdgeSx[PINNED_EDGE_SELECTOR];
      expect(edge.borderRight(theme)).toBe(
        `2px solid ${theme.palette.divider}`,
      );
      const shadow = edge.boxShadow(theme);
      expect(shadow).toMatch(/^4px 0 8px -4px rgba\(0, 0, 0, /);
      expect(shadow).toContain(mode === "dark" ? "0.6)" : "0.16)");
    },
  );
});
