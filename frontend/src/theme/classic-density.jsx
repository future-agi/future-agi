import React, { createContext, forwardRef, useContext, useMemo } from "react";
import PropTypes from "prop-types";
import { ThemeProvider, useTheme } from "@mui/material/styles";
import { createSpacing } from "@mui/system";

// Surfaces that keep the pre-density look (the projects list and loading
// states): MUI's stock 8px spacing step, and the table sizes from before the
// app-wide 90% / 80% scale.

export const CLASSIC_SPACING_UNIT = 8;

export const classicSpacing = createSpacing(CLASSIC_SPACING_UNIT);

export const CLASSIC_ROW_HEIGHT = { compact: 28, default: 36, twoLine: 48 };
export const CLASSIC_TABLE_HEADER_HEIGHT = { compact: 28, default: 32 };

const ClassicDensityContext = createContext(false);

export function useClassicDensity() {
  return useContext(ClassicDensityContext);
}

export function ClassicDensity({ children }) {
  // useTheme falls back to MUI's default theme, so this also works where no
  // app ThemeProvider is mounted yet (boot splash, isolated tests).
  const outer = useTheme();
  const theme = useMemo(() => ({ ...outer, spacing: classicSpacing }), [outer]);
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
