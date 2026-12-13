import { createTheme } from "@mui/material/styles";
import { describe, expect, it } from "vitest";
import {
  PHONE_SHEET_MIN_HEIGHT,
  phoneSheetTop,
  rightDrawerLayer,
} from "../drawerLayer";

const theme = createTheme();

describe("right drawer layer", () => {
  it("covers the phone top bar below md and keeps the given layer from md up", () => {
    const layer = rightDrawerLayer(theme, 1099);
    // Above the 48 px mobile bar (appBar) and the legacy header (appBar + 1).
    expect(layer.xs).toBeGreaterThan(theme.zIndex.appBar + 1);
    // Pickers, menus and dialogs opened from the drawer still show on top.
    expect(layer.xs).toBeLessThan(theme.zIndex.drawer);
    expect(layer.xs).toBeLessThan(theme.zIndex.modal);
    expect(layer.md).toBe(1099);
  });

  it("keeps a persistent drawer's own md+ layer", () => {
    expect(rightDrawerLayer(theme, 2)).toEqual({
      xs: theme.zIndex.appBar + 2,
      md: 2,
    });
  });
});

describe("phone sheet top", () => {
  it("covers the screen from its top when the host sets no floor", () => {
    expect(phoneSheetTop(0, 844)).toBe(0);
    expect(phoneSheetTop(undefined, 844)).toBe(0);
    expect(phoneSheetTop(Number.NaN, 844)).toBe(0);
    expect(phoneSheetTop(-12, 844)).toBe(0);
  });

  it("starts below the host's heading and status line", () => {
    expect(phoneSheetTop(369, 844)).toBe(369);
    expect(phoneSheetTop(364.6, 780)).toBe(365);
  });

  it("never leaves the sheet shorter than its minimum height", () => {
    expect(PHONE_SHEET_MIN_HEIGHT).toBe(320);
    expect(phoneSheetTop(700, 844)).toBe(844 - PHONE_SHEET_MIN_HEIGHT);
    expect(phoneSheetTop(400, 500)).toBe(500 - PHONE_SHEET_MIN_HEIGHT);
    expect(phoneSheetTop(400, 200)).toBe(0);
  });
});
