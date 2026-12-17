import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { dsPalette } from "src/theme/ds-tokens";
import AddCheckDialog from "../AddCheckDialog";

function parseColor(raw) {
  const s = String(raw || "").trim();
  if (s.startsWith("#")) {
    const hex = s.slice(1);
    const full =
      hex.length === 3
        ? hex
            .split("")
            .map((c) => c + c)
            .join("")
        : hex;
    return {
      r: parseInt(full.slice(0, 2), 16),
      g: parseInt(full.slice(2, 4), 16),
      b: parseInt(full.slice(4, 6), 16),
      a: 1,
    };
  }
  const m = s.match(
    /rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/i,
  );
  if (!m) throw new Error(`Unsupported color: ${s}`);
  return {
    r: Number(m[1]),
    g: Number(m[2]),
    b: Number(m[3]),
    a: m[4] === undefined ? 1 : Number(m[4]),
  };
}

function compositeOver(fg, bg) {
  const a = fg.a;
  return {
    r: fg.r * a + bg.r * (1 - a),
    g: fg.g * a + bg.g * (1 - a),
    b: fg.b * a + bg.b * (1 - a),
    a: 1,
  };
}

function relativeLuminance({ r, g, b }) {
  const chan = (c) => {
    const v = c / 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b);
}

function contrastRatio(fgRaw, bgRaw, surfaceRaw) {
  const surface = parseColor(surfaceRaw);
  const bg = compositeOver(parseColor(bgRaw), surface);
  const fg = compositeOver(parseColor(fgRaw), bg);
  const l1 = relativeLuminance(fg);
  const l2 = relativeLuminance(bg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function buildDsTheme(mode) {
  return createTheme({
    palette: dsPalette(mode),
  });
}

describe("AddCheckDialog badge contrast in light and dark modes", () => {
  it.each(["dark", "light"])(
    "renders First-party and group badges with >= 4.5:1 WCAG AA contrast in %s mode",
    (mode) => {
      const palette = dsPalette(mode);
      const theme = buildDsTheme(mode);
      const surface = palette.background.paper;

      render(
        <ThemeProvider theme={theme}>
          <AddCheckDialog
            open
            onClose={vi.fn()}
            configured={new Set()}
            onPick={vi.fn()}
          />
        </ThemeProvider>,
      );

      const firstPartyBadges = screen.getAllByTestId("first-party-badge");
      expect(firstPartyBadges.length).toBeGreaterThan(0);

      for (const badge of firstPartyBadges) {
        const style = window.getComputedStyle(badge);
        expect(style.color).not.toMatch(/^rgba\(/i);
        const ratio = contrastRatio(
          style.color,
          style.backgroundColor,
          surface,
        );
        expect(ratio).toBeGreaterThanOrEqual(4.5);
      }

      const groupBadge = screen.getByTestId("group-badge-futureagi");
      const groupStyle = window.getComputedStyle(groupBadge);
      expect(groupStyle.color).not.toMatch(/^rgba\(/i);
      expect(parseFloat(groupStyle.fontSize)).toBeGreaterThanOrEqual(11);
      const groupRatio = contrastRatio(
        groupStyle.color,
        groupStyle.backgroundColor,
        surface,
      );
      expect(groupRatio).toBeGreaterThanOrEqual(4.5);

      const railSurface = mode === "dark" ? "#101012" : "#F7F7F8";

      const activeRailCount = screen.getByTestId("rail-count-active");
      const activeRailStyle = window.getComputedStyle(activeRailCount);
      expect(activeRailStyle.color).not.toMatch(/^rgba\(/i);
      expect(
        contrastRatio(
          activeRailStyle.color,
          activeRailStyle.backgroundColor,
          railSurface,
        ),
      ).toBeGreaterThanOrEqual(4.5);

      const inactiveRailCounts = screen.getAllByTestId("rail-count");
      expect(inactiveRailCounts.length).toBeGreaterThan(0);
      for (const pill of inactiveRailCounts) {
        const pillStyle = window.getComputedStyle(pill);
        expect(pillStyle.color).not.toMatch(/^rgba\(/i);
        expect(
          contrastRatio(
            pillStyle.color,
            pillStyle.backgroundColor,
            railSurface,
          ),
        ).toBeGreaterThanOrEqual(4.5);
      }

      const partnerHeading = screen.getByText(/Third-Party Partners \(\d+\)/);
      const partnerStyle = window.getComputedStyle(partnerHeading);
      expect(
        contrastRatio(
          partnerStyle.color,
          partnerStyle.backgroundColor,
          railSurface,
        ),
      ).toBeGreaterThanOrEqual(4.5);

      const categoriesHeading = screen.getByText("Categories");
      const categoriesStyle = window.getComputedStyle(categoriesHeading);
      expect(
        contrastRatio(
          categoriesStyle.color,
          categoriesStyle.backgroundColor,
          railSurface,
        ),
      ).toBeGreaterThanOrEqual(4.5);

      const availableCount = screen.getByText(/\d+ available/);
      const availableStyle = window.getComputedStyle(availableCount);
      expect(
        contrastRatio(
          availableStyle.color,
          availableStyle.backgroundColor,
          surface,
        ),
      ).toBeGreaterThanOrEqual(4.5);

      const groupCount = screen.getByTestId("group-count-futureagi");
      const groupCountStyle = window.getComputedStyle(groupCount);
      expect(
        contrastRatio(
          groupCountStyle.color,
          groupCountStyle.backgroundColor,
          surface,
        ),
      ).toBeGreaterThanOrEqual(4.5);
    },
  );
});
