/* eslint-disable react/prop-types */
// The compare page's dataset rail must stay usable on a phone: below the sm
// breakpoint it stacks above the panel as one full-width wrapping strip, every
// dataset entry is a keyboard-reachable toggle and long names wrap instead of
// being clipped. From sm up the original rail widths are kept.
//
// jsdom does not evaluate media queries, so the effective value at a width is
// read from the emotion rules directly: MUI puts responsive xs values in a
// `(min-width:0px)` block and sm values in a `(min-width:600px)` block, both
// over the plain rules.
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../CompareDatasetEvalsCards", () => ({
  default: () => <div data-testid="compare-panel" />,
}));

import CompareSummaryTab from "../CompareSummaryTab";

const LONG_NAME =
  "customer-support-transcripts-2026-q3-multilingual-evaluation-split-holdout-v12";
const NAMES = ["Baseline dataset", LONG_NAME];

const XS_MEDIA = "min-width:0px";
const SM_MEDIA = "min-width:600px";

// Last declaration of `prop` for `el`, from top-level rules (media = null) or
// from rules inside the matching media block. Reads cssText so properties the
// jsdom style parser does not model (overflow-wrap) are still seen.
// Vendor pseudo-elements (::-moz-focus-inner) are not valid for matches().
const matches = (el, selector) => {
  try {
    return el.matches(selector);
  } catch {
    return false;
  }
};

const declared = (el, prop, media = null) => {
  let value;
  const pattern = new RegExp(`(?:^|[;{\\s])${prop}\\s*:\\s*([^;}]+)`, "g");
  for (const sheet of Array.from(document.styleSheets)) {
    for (const rule of Array.from(sheet.cssRules)) {
      const mediaText = rule.media
        ? rule.media.mediaText.replace(/\s+/g, "")
        : null;
      if (media === null ? mediaText !== null : mediaText !== `(${media})`) {
        continue;
      }
      const styleRules = rule.cssRules ? Array.from(rule.cssRules) : [rule];
      for (const styleRule of styleRules) {
        if (!styleRule.selectorText || !matches(el, styleRule.selectorText)) {
          continue;
        }
        const body = styleRule.cssText.slice(styleRule.cssText.indexOf("{"));
        for (const match of body.matchAll(pattern)) value = match[1].trim();
      }
    }
  }
  return value;
};

const atPhone = (el, prop) =>
  declared(el, prop, XS_MEDIA) ?? declared(el, prop);
const atSm = (el, prop) => declared(el, prop, SM_MEDIA) ?? atPhone(el, prop);

const renderRail = () => {
  render(
    <ThemeProvider theme={createTheme()}>
      <CompareSummaryTab
        selectedDatasetData={NAMES}
        selectedDatasets={["ds-1", "ds-2"]}
        setIsChooseWinnerButtonVisible={vi.fn()}
        isCommonColumn
        commonColumn={[]}
        baseColumn="input"
      />
    </ThemeProvider>,
  );
  const compare = screen.getByRole("button", { name: /compare/i });
  const list = compare.parentElement;
  const rail = list.parentElement;
  const layout = rail.parentElement;
  return { compare, list, rail, layout };
};

describe("compare page dataset rail", () => {
  afterEach(cleanup);

  it("stacks above the panel as a full-width wrapping strip on a phone", () => {
    const { list, rail, layout } = renderRail();

    expect(atPhone(layout, "flex-direction")).toBe("column");
    // One page scroll on a phone: the strip and the panel are not squeezed
    // into a fixed-height box.
    expect(atPhone(layout, "height")).toBe("auto");
    expect(atPhone(rail, "width")).toBe("100%");
    expect(atPhone(rail, "border-right")).toMatch(/^0(px)?\b/);
    expect(atPhone(rail, "border-bottom")).toBe(
      "1px solid var(--border-light)",
    );
    expect(atPhone(list, "width")).toBe("100%");
    expect(atPhone(list, "display")).toBe("flex");
    expect(atPhone(list, "flex-wrap")).toBe("wrap");
  });

  it("makes every dataset entry a keyboard-reachable toggle", async () => {
    const user = userEvent.setup();
    const { compare } = renderRail();

    expect(compare).toHaveAttribute("aria-pressed", "true");
    const entries = NAMES.map((name) =>
      screen.getByRole("button", { name: new RegExp(name) }),
    );
    entries.forEach((entry) =>
      expect(entry).toHaveAttribute("aria-pressed", "false"),
    );

    await user.tab();
    expect(compare).toHaveFocus();
    for (const entry of entries) {
      await user.tab();
      expect(entry).toHaveFocus();
    }
    // Focus alone shows the full name, so a clipped desktop label is readable.
    expect(await screen.findByRole("tooltip")).toHaveTextContent(LONG_NAME);

    await user.keyboard("{Enter}");
    expect(entries[1]).toHaveAttribute("aria-pressed", "true");
    expect(entries[0]).toHaveAttribute("aria-pressed", "false");
    expect(compare).toHaveAttribute("aria-pressed", "false");
  });

  it("wraps long dataset names on a phone instead of clipping them", () => {
    renderRail();

    const name = screen.getByText(LONG_NAME);
    expect(atPhone(name, "white-space")).toBe("normal");
    expect(atPhone(name, "overflow-wrap")).toBe("anywhere");
    const entry = screen.getByRole("button", { name: new RegExp(LONG_NAME) });
    expect(atPhone(entry, "width")).toBe("auto");
    expect(atPhone(entry, "min-width")).toBe("0");
  });

  it("keeps the original rail widths from the sm breakpoint up", () => {
    const { compare, list, rail, layout } = renderRail();

    expect(atSm(layout, "flex-direction") ?? "row").toBe("row");
    expect(atSm(layout, "height")).toBe("87vh");
    expect(atSm(rail, "width")).toBe("17.5%");
    expect(atSm(rail, "border-right")).toBe("1px solid var(--border-light)");
    expect(atSm(list, "width")).toBe("90%");
    expect(atSm(list, "margin-top")).toBe("20px");
    expect(atSm(list, "display") ?? "block").toBe("block");
    expect(atSm(compare, "width")).toBe("100%");

    const name = screen.getByText(LONG_NAME);
    expect(atSm(name, "white-space")).toBe("nowrap");
    const entry = name.parentElement;
    expect(atSm(entry, "margin-top")).toBe("18px");
  });
});
