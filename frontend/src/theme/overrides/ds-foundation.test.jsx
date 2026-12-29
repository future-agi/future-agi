import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import {
  Button,
  ButtonBase,
  Checkbox,
  CssBaseline,
  Table,
  TableBody,
  TableRow,
  TableCell,
  Typography,
} from "@mui/material";
import { palette } from "../palette";
import { typography } from "../typography";
import { customShadows } from "../custom-shadows";
import { dsSize, dsShape } from "../ds-tokens";
import { componentsOverrides } from "./index";

const rgb = (hex) =>
  `rgb(${hex
    .slice(1)
    .match(/../g)
    .map((v) => parseInt(v, 16))
    .join(", ")})`;
describe.each(["light", "dark"])("pinned component geometry in %s", (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    typography,
    customShadows: customShadows(mode),
    shape: dsShape,
  });
  theme.components = componentsOverrides(theme);
  it("retains primary state styling when layering v0.2 density", () => {
    render(
      <ThemeProvider theme={theme}>
        <Button color="primary" variant="contained">
          Save changes
        </Button>
      </ThemeProvider>,
    );
    const style = getComputedStyle(screen.getByRole("button"));
    expect(style.height).toBe(`${dsSize.control.md}px`);
    // DS v0.2.5 Decision D1: brand purple in light, monochrome near-white in dark.
    const main = theme.palette.primary;
    expect(style.backgroundColor).toBe(rgb(main.main));
    expect(style.color).toBe(rgb(main.contrastText));
    expect(style.fontSize).toBe(typography.button.fontSize);
  });
  it("draws the small text of a button in the page's font", () => {
    render(
      <ThemeProvider theme={theme}>
        <CssBaseline />
        <ButtonBase>
          <Typography variant="s1">Past 7D</Typography>
        </ButtonBase>
        <button type="button">What users want</button>
      </ThemeProvider>,
    );
    // The size alone comes from the text style; the family is the page's.
    expect(typography.s1.fontFamily).toBeUndefined();
    for (const button of screen.getAllByRole("button"))
      expect(["inherit", typography.fontFamily]).toContain(
        getComputedStyle(button).fontFamily,
      );
  });
  it("uses the same control color for checked and indeterminate", () => {
    render(
      <ThemeProvider theme={theme}>
        <Checkbox checked inputProps={{ "aria-label": "Checked" }} />
        <Checkbox indeterminate inputProps={{ "aria-label": "Mixed" }} />
      </ThemeProvider>,
    );
    for (const label of ["Checked", "Mixed"])
      expect(
        getComputedStyle(screen.getByLabelText(label).parentElement).color,
      ).toBe(rgb(theme.palette.control.checked));
  });
  it("keeps 32px rows rather than the v0.1 36px rows", () => {
    render(
      <ThemeProvider theme={theme}>
        <Table>
          <TableBody>
            <TableRow>
              <TableCell>Value</TableCell>
            </TableRow>
          </TableBody>
        </Table>
      </ThemeProvider>,
    );
    const style = getComputedStyle(screen.getByRole("cell"));
    expect(style.height).toBe(`${dsSize.row.default}px`);
    expect(style.lineHeight).toBe(typography.body_sm.lineHeight);
  });
});
