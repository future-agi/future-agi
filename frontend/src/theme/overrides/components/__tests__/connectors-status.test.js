import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import { palette } from "src/theme/palette";
import { cssBaseline } from "../css-baseline";

// regression L-37 (F4). Below sm the Connectors grid's Status cell must show
// "Connectors off" whole, on up to two lines, without touching Gateway files,
// AG column widths or the shared status badge anywhere else. The only fix
// allowed is one cssBaseline rule scoped to this exact selector.
const SCOPE = '[data-testid="integrations-grid"] .ag-cell[col-id="status"]';
const BASE_KEYS = [
  "*",
  "html",
  "body",
  ".row-hover-action",
  [
    "tr:hover .row-hover-action",
    "tr:focus-within .row-hover-action",
    ".MuiDataGrid-row:hover .row-hover-action",
    ".MuiDataGrid-row:focus-within .row-hover-action",
    ".ag-row-hover .row-hover-action",
    ".ag-row-focus .row-hover-action",
    ".row-hover-action:focus-visible",
  ].join(", "),
  "@media (hover: none)",
  "#root, #__next",
  "input",
  "img",
];
const WIDTH_KEYS = [
  "width",
  "minWidth",
  "maxWidth",
  "flex",
  "flexBasis",
  "inlineSize",
  "minInlineSize",
  "maxInlineSize",
];

// Every nested selector key under an object, with its value.
function walk(node, path = [], out = []) {
  Object.entries(node || {}).forEach(([key, value]) => {
    if (value && typeof value === "object") {
      out.push({ path: [...path, key], value });
      walk(value, [...path, key], out);
    }
  });
  return out;
}

describe.each(["light", "dark"])("Connectors Status cell in %s", (mode) => {
  const theme = createTheme({ palette: palette(mode) });
  const overrides = cssBaseline(theme).MuiCssBaseline.styleOverrides;
  const phone = theme.breakpoints.down("sm");

  it("adds exactly one phone-only rule and leaves desktop keys unchanged", () => {
    expect(Object.keys(overrides)).toEqual([...BASE_KEYS, phone]);
    // Nothing at desktop names the Connectors grid or its Status column.
    BASE_KEYS.forEach((key) => {
      expect(JSON.stringify(overrides[key] ?? {})).not.toMatch(
        /integrations-grid|col-id/,
      );
    });
  });

  it("scopes every phone selector to the Connectors Status cell", () => {
    const rule = overrides[phone];
    const selectors = Object.keys(rule);
    expect(selectors.length).toBeGreaterThan(0);
    selectors.forEach((selector) => {
      selector.split(",").forEach((part) => {
        expect(part.trim().startsWith(SCOPE)).toBe(true);
      });
    });
  });

  it("pads the Status cell by 6px inline and does not size AG columns", () => {
    const cell = overrides[phone][SCOPE];
    expect(cell.paddingLeft).toBe("6px");
    expect(cell.paddingRight).toBe("6px");
    walk(overrides[phone]).forEach(({ value }) => {
      WIDTH_KEYS.forEach((key) => {
        expect(value).not.toHaveProperty(key);
      });
    });
  });

  it("lets the status label wrap naturally with no ellipsis", () => {
    const rule = overrides[phone];
    const label = rule[`${SCOPE} .MuiTypography-root`];
    expect(label.whiteSpace).toBe("normal");
    expect(label.textOverflow).toBe("clip");
    expect(label.overflow).toBe("visible");
    const badge = rule[`${SCOPE} span:has(> .MuiTypography-root)`];
    expect(badge.height).toBe("auto");
  });
});
