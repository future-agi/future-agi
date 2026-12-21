import React, { createContext, forwardRef, useContext, useMemo } from "react";
import merge from "lodash/merge";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import {
  createTheme,
  ThemeProvider as MuiThemeProvider,
  useTheme,
} from "@mui/material/styles";
import { useSettingsContext } from "src/components/settings/context/settings-context";

import { createContrast } from "../options/contrast";
import { palette } from "../palette";
import { shadows } from "../shadows";
import { customShadows } from "../custom-shadows";
import { typography } from "./typography";
import { componentsOverrides } from "./overrides";

// Stock density: the projects list and the loading states keep the sizes they
// had before the app-wide compact density (8px spacing step, the previous
// type roles and component overrides). The files in this folder are the
// pre-compact copies of the theme modules; only colours, shadows and shape
// come from the app theme so light/dark mode still match.

const StockDensityContext = createContext(false);

// True inside <StockDensity>. Shared components that hard-code a size (for
// example DataTable) read it to keep their stock value there.
export function useStockDensity() {
  return useContext(StockDensityContext);
}

export const STOCK_SPACING = 8;

// One stock theme per app theme and contrast, shared by every loader on the page.
const stockThemes = new WeakMap();

function buildStockTheme(outer, themeContrast) {
  // Under the app theme, reuse its colours and shadows. Under a bare theme
  // (tests, isolated renders) build them, since the overrides read
  // customShadows and the design-system palette keys.
  const mode = outer.palette?.mode === "dark" ? "dark" : "light";
  const appTheme = Boolean(outer.customShadows);
  const stock = createTheme({
    palette: appTheme ? outer.palette : palette(mode),
    customShadows: appTheme ? outer.customShadows : customShadows(mode),
    direction: outer.direction,
    shadows: appTheme ? outer.shadows : shadows(mode),
    shape: outer.shape,
    spacing: STOCK_SPACING,
    typography,
  });
  const contrast = createContrast(themeContrast, mode);
  stock.stockDensity = true;
  stock.components = merge(componentsOverrides(stock), contrast.components);
  return stock;
}

function getStockTheme(outer, themeContrast) {
  // Already stock (nested <StockDensity>): reuse it.
  if (outer.stockDensity) return outer;
  let byContrast = stockThemes.get(outer);
  if (!byContrast) {
    byContrast = new Map();
    stockThemes.set(outer, byContrast);
  }
  let stock = byContrast.get(themeContrast);
  if (!stock) {
    stock = buildStockTheme(outer, themeContrast);
    byContrast.set(themeContrast, stock);
  }
  return stock;
}

export function StockDensity({ children }) {
  const outer = useTheme();
  const settings = useSettingsContext();
  const themeContrast = settings?.themeContrast;

  const theme = useMemo(
    () => getStockTheme(outer, themeContrast),
    [outer, themeContrast],
  );

  // Nested <StockDensity> already sits inside the stock body1 typography scope.
  if (outer.stockDensity) {
    return (
      <StockDensityContext.Provider value>
        <MuiThemeProvider theme={theme}>{children}</MuiThemeProvider>
      </StockDensityContext.Provider>
    );
  }

  return (
    <StockDensityContext.Provider value>
      <MuiThemeProvider theme={theme}>
        <Box
          data-stock-density-scope=""
          sx={{
            display: "contents",
            ...theme.typography.body1,
          }}
        >
          {children}
        </Box>
      </MuiThemeProvider>
    </StockDensityContext.Provider>
  );
}

StockDensity.propTypes = {
  children: PropTypes.node,
};

// Wraps a component so it always renders at stock density. The wrapper keeps
// the wrapped component's props (and forwards a ref).
/**
 * @template P
 * @param {import("react").ComponentType<P>} Component
 * @returns {import("react").ComponentType<P>}
 */
export function withStockDensity(Component) {
  const StockDensityWrapped = forwardRef(
    function StockDensityWrapped(props, ref) {
      return (
        <StockDensity>
          <Component {...props} ref={ref} />
        </StockDensity>
      );
    },
  );
  StockDensityWrapped.displayName = `withStockDensity(${
    Component.displayName || Component.name || "Component"
  })`;
  return StockDensityWrapped;
}

// sx value that keeps its stock size inside <StockDensity>, for example
// sx={{ fontSize: stockSize(12, 11) }}.
export const stockSize = (stockValue, compactValue) => (theme) =>
  theme.stockDensity ? stockValue : compactValue;
