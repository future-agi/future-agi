import React, { createContext, forwardRef, useContext, useMemo } from "react";
import PropTypes from "prop-types";
import { ThemeProvider, useTheme } from "@mui/material/styles";
import createTypography from "@mui/material/styles/createTypography";
import { createSpacing } from "@mui/system";
import merge from "lodash/merge";
import { classicDsSize, classicDsTypography } from "./classic-tokens";
import { makeTypography } from "./typography";
import { componentsOverrides } from "./overrides";

// Surfaces that keep the pre-density look (the projects list and loading
// states). Inside <ClassicDensity> the theme is rebuilt with the values from
// before the app-wide 90% text / 80% spacing scale: MUI's stock 8px spacing,
// the pre-density type roles, and the pre-density button, chip, input, tab,
// menu and table-cell roles (componentsOverrides(theme, "classic")). DataTable
// reads useClassicDensity() for its own row, header and text sizes.

export const CLASSIC_SPACING_UNIT = 8;

export const classicSpacing = createSpacing(CLASSIC_SPACING_UNIT);

export const CLASSIC_ROW_HEIGHT = classicDsSize.row;
export const CLASSIC_TABLE_HEADER_HEIGHT = classicDsSize.tableHeader;

const classicTypographyOptions = makeTypography(classicDsTypography, "classic");

// One classic theme per outer theme object (light/dark, contrast changes).
const cache = new WeakMap();

export function createClassicTheme(outer) {
  const cached = cache.get(outer);
  if (cached) return cached;
  const base = {
    ...outer,
    spacing: classicSpacing,
    typography: createTypography(outer.palette, classicTypographyOptions),
  };
  // The app's component overrides need the app palette and shadows; under a
  // bare or partial theme (no app ThemeProvider) only spacing and type change.
  const theme =
    outer.palette?.border && outer.customShadows
      ? {
          ...base,
          components: merge(
            {},
            outer.components,
            componentsOverrides(base, "classic"),
          ),
        }
      : base;
  cache.set(outer, theme);
  return theme;
}

const ClassicDensityContext = createContext(false);

export function useClassicDensity() {
  return useContext(ClassicDensityContext);
}

export function ClassicDensity({ children }) {
  // useTheme falls back to MUI's default theme, so this also works where no
  // app ThemeProvider is mounted yet (boot splash, isolated tests).
  const outer = useTheme();
  const theme = useMemo(() => createClassicTheme(outer), [outer]);
  return (
    <ClassicDensityContext.Provider value>
      <ThemeProvider theme={theme}>{children}</ThemeProvider>
    </ClassicDensityContext.Provider>
  );
}

ClassicDensity.propTypes = { children: PropTypes.node };

// Wraps a component so it always renders at classic density; refs pass through.
export function withClassicDensity(Component) {
  const Wrapped = forwardRef(function ClassicDensityWrapped(props, ref) {
    return (
      <ClassicDensity>
        <Component {...props} ref={ref} />
      </ClassicDensity>
    );
  });
  Wrapped.displayName = `withClassicDensity(${
    Component.displayName ||
    Component.render?.displayName ||
    Component.render?.name ||
    Component.name ||
    "Component"
  })`;
  Wrapped.propTypes = Component.propTypes;
  Wrapped.defaultProps = Component.defaultProps;
  return Wrapped;
}
