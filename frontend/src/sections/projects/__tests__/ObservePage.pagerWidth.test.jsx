import React from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";
import ObservePage from "../ObservePage";
import CursorGridPagination from "../LLMTracing/CursorGridPagination";

vi.mock("../../project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({
    headerConfig: {},
    setActiveViewConfig: vi.fn(),
  }),
}));
vi.mock("../ObserveHeader", () => ({ default: () => null }));
vi.mock("src/components/observe-tabs", () => ({
  ObserveTabBar: () => null,
  TabContextMenu: () => null,
  ViewConfigModal: () => null,
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({}),
}));
vi.mock("src/api/project/saved-views", () => ({
  SAVED_VIEWS_KEY: "saved-views",
  useGetSavedViews: () => ({}),
}));
vi.mock("../ReplayDrawer/ReplayDrawer", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme();
const sm = theme.breakpoints.values.sm;
const phoneQuery = theme.breakpoints.down("sm").replace("@media ", "");
const allWidths = { min: 0, max: Infinity, eligible: true };

const mediaQueryIsScreen = (query) => {
  const mediaType = query.match(/^(?:\s*not\s+)?([\w-]+)/i)?.[1];
  const negated = /^\s*not\b/i.test(query);
  if (!mediaType || mediaType === "and") return true;
  // Keep negated queries eligible unless their boolean complement is fully
  // evaluated below; this avoids dropping rules such as `not screen`.
  if (negated) return true;
  return mediaType !== "print";
};

const mediaWidths = (condition) =>
  condition.split(",").map((query) => {
    // Evaluate MUI's pixel-width bounds; don't narrow other media conditions.
    if (/\b(?:not|or)\b/i.test(query)) {
      return { ...allWidths, eligible: mediaQueryIsScreen(query) };
    }
    let { min, max } = allWidths;
    for (const [, limit, px] of query.matchAll(
      /\(\s*(min|max)-width\s*:\s*(\d+(?:\.\d+)?)px\s*\)/gi,
    )) {
      if (limit.toLowerCase() === "min") min = Math.max(min, Number(px));
      else max = Math.min(max, Number(px));
    }
    return { min, max, eligible: mediaQueryIsScreen(query) };
  });

const intersectWidths = (outer, inner) =>
  outer
    .flatMap((a) =>
      inner.map((b) => ({
        min: Math.max(a.min, b.min),
        max: Math.min(a.max, b.max),
        eligible: a.eligible !== false && b.eligible !== false,
      })),
    )
    .filter(({ min, max }) => min <= max);

const supportsCondition = (condition) => {
  if (typeof CSS !== "undefined" && typeof CSS.supports === "function") {
    return CSS.supports(condition);
  }

  // JSDOM has no CSS.supports; cover the conditions used by this scan while
  // still rejecting an unsupported declaration such as display: banana.
  // Boolean OR expressions need branch evaluation; scan them conservatively
  // rather than requiring every branch to be supported.
  if (/\bor\b/i.test(condition)) return true;
  const negated = /^\s*not\b/i.test(condition);
  const supported =
    condition
      .replace(/^\s*not\s+/i, "")
      .match(/\(([^:()]+):\s*([^()]+)\)/g)
      ?.every((clause) => {
        const [, property, value] = clause.match(
          /^\(\s*([^:()]+):\s*([^()]+)\s*\)$/,
        );
        if (property.trim().toLowerCase() === "display") {
          return /^(?:block|contents|flex|flow-root|grid|inline|inline-block|inline-flex|inline-grid|list-item|none|table|table-cell|table-row)$/i.test(
            value.trim(),
          );
        }
        return true;
      }) ?? true;
  return negated ? !supported : supported;
};

const phoneRanges = mediaWidths(phoneQuery);

const matchesSelector = (element, selector) => {
  try {
    return element.matches(selector);
  } catch (error) {
    // Some browser-valid selectors (e.g. forms of :has()) fail in JSDOM.
    if (error.name !== "SyntaxError") throw error;
    return false;
  }
};

// JSDOM doesn't evaluate media queries. Keep the width ranges with each
// declaration, including ancestor rules that may supply inherited variables.
// This is the single CSSOM style reader used by both sets of assertions.
const matchingRules = (elements) => {
  const matching = new Map();
  for (const element of elements) {
    for (
      let node = element;
      node && !matching.has(node);
      node = node.parentElement
    ) {
      matching.set(node, []);
    }
  }
  const visit = (rules, widths, depth = 0, exactPhone = false) => {
    if (!widths.length) return;
    for (const rule of rules) {
      // JSDOM's selector engine can throw on vendor pseudo-elements. Keep
      // any other selector branches intact.
      const selector = rule.selectorText?.replace(
        /::-[\w-]+|:-ms-input-placeholder/g,
        ":not(*)",
      );
      if (selector) {
        for (const [element, entries] of matching) {
          if (matchesSelector(element, selector)) {
            entries.push({ style: rule.style, widths, exactPhone });
          }
        }
      }
      if (rule.cssRules) {
        const media = rule.type === CSSRule.MEDIA_RULE;
        const supports = rule.type === CSSRule.SUPPORTS_RULE;
        const nestedWidths = media
          ? intersectWidths(widths, mediaWidths(rule.conditionText))
          : supports && !supportsCondition(rule.conditionText)
            ? widths.map((range) => ({ ...range, eligible: false }))
            : widths;
        visit(
          rule.cssRules,
          nestedWidths,
          depth + 1,
          depth === 0 && media && rule.conditionText === phoneQuery,
        );
      }
    }
  };
  for (const sheet of document.styleSheets) visit(sheet.cssRules, [allWidths]);
  return matching;
};

const phoneWidths = (matching) => {
  const boundaries = new Set(phoneRanges.flatMap(({ min, max }) => [min, max]));
  for (const rules of matching.values()) {
    for (const { widths } of rules) {
      for (const phone of phoneRanges) {
        for (const { min, max } of intersectWidths(widths, [phone])) {
          boundaries.add(min);
          boundaries.add(max);
        }
      }
    }
  }
  const ordered = [...boundaries].sort((a, b) => a - b);
  return ordered.flatMap((width, index) => [
    width,
    ordered[index + 1] === undefined ? width : (width + ordered[index + 1]) / 2,
  ]);
};

// Select either the rules active at a sampled width or the declarations
// directly inside the exact phone query, independently of the width scan.
const selectStyles = (rules, widthOrQuery) =>
  rules
    .filter(({ widths, exactPhone }) =>
      widthOrQuery === phoneQuery
        ? exactPhone && widths.some(({ eligible }) => eligible !== false)
        : widths.some(
            ({ min, max, eligible }) =>
              eligible !== false && min <= widthOrQuery && widthOrQuery <= max,
          ),
    )
    .map(({ style }) => style);

const widerWidths = (matching) => {
  const boundaries = new Set([sm]);
  for (const rules of matching.values()) {
    for (const { widths } of rules) {
      for (const { min, max } of widths) {
        if (min >= sm) boundaries.add(min);
        if (max >= sm && Number.isFinite(max)) boundaries.add(max);
      }
    }
  }
  // Check the inclusive edges and one width in each gap, where the set of
  // active rules cannot change. Also check beyond the last finite boundary.
  return [...boundaries]
    .sort((a, b) => a - b)
    .flatMap((width, i, ordered) => [
      width,
      ordered[i + 1] === undefined ? width + 1 : (width + ordered[i + 1]) / 2,
    ]);
};

const valuesFor = (styles, property) =>
  styles
    .map((style) => style.getPropertyValue(property).trim())
    .filter(Boolean);

const resolveVariables = (value, lookup) =>
  value.replace(
    /var\(\s*(--[\w-]+)\s*(?:,\s*([^()]*))?\)/gi,
    (reference, name, fallback) =>
      lookup(name) ?? fallback?.trim() ?? reference,
  );

const customProperty = (active, element, name, seen = []) => {
  for (let node = element; node; node = node.parentElement) {
    // Last matching declaration in source order, with inline styles last.
    const value = valuesFor(active.get(node), name).at(-1);
    if (!value || /^(?:inherit|unset)$/i.test(value)) continue;
    if (
      /^initial$/i.test(value) ||
      seen.some(([owner, key]) => owner === node && key === name)
    ) {
      return undefined;
    }
    // Resolve references where the custom property is defined, not where its
    // inherited value is used.
    return resolveVariables(value, (key) =>
      customProperty(active, node, key, [...seen, [node, name]]),
    );
  }
  return undefined;
};

const fullSize =
  /^(?:100(?:\.0+)?%|calc\(\s*100(?:\.0+)?%\s*\)|stretch|(?:-webkit-)?fill-available)$/i;
const fullLineDeclarations = (styles, lookup) =>
  ["flex-basis", "flex", "width", "min-width", "inline-size", "min-inline-size"]
    .flatMap((property) =>
      valuesFor(styles, property).map((value) => [
        property,
        resolveVariables(value, lookup),
      ]),
    )
    .filter(([property, value]) =>
      property === "flex"
        ? value
            .match(/(?:[^\s()]+|\([^()]*\))+/g)
            ?.some((token) => fullSize.test(token))
        : fullSize.test(value),
    );

const assertNoForcedLine = (items, matching) => {
  for (const width of widerWidths(matching)) {
    const active = new Map(
      [...matching].map(([element, rules]) => [
        element,
        [...selectStyles(rules, width), element.style],
      ]),
    );
    for (const [item, element] of Object.entries(items)) {
      expect(
        fullLineDeclarations(active.get(element), (name) =>
          customProperty(active, element, name),
        ),
        `${item} at ${width}px`,
      ).toEqual([]);
    }
  }
};

const assertPhoneLayout = ({ pager, controls }, matching) => {
  for (const width of phoneWidths(matching)) {
    const pagerStyles = selectStyles(matching.get(pager), width);
    const controlStyles = selectStyles(matching.get(controls), width);
    expect(
      valuesFor(pagerStyles, "flex-wrap").at(-1),
      `pager at ${width}px`,
    ).toBe("wrap");
    expect(
      valuesFor(controlStyles, "flex-basis").at(-1),
      `controls basis at ${width}px`,
    ).toBe("100%");
    expect(
      valuesFor(controlStyles, "flex-wrap").at(-1),
      `controls wrap at ${width}px`,
    ).toBe("wrap");
    expect(
      valuesFor(controlStyles, "justify-content").at(-1),
      `controls alignment at ${width}px`,
    ).toBe("flex-end");
  }
  const pagerStyles = selectStyles(matching.get(pager), phoneQuery);
  const controlStyles = selectStyles(matching.get(controls), phoneQuery);
  expect(valuesFor(pagerStyles, "flex-wrap").at(-1)).toBe("wrap");
  expect(valuesFor(controlStyles, "flex-basis").at(-1)).toBe("100%");
  expect(valuesFor(controlStyles, "flex-wrap").at(-1)).toBe("wrap");
  expect(valuesFor(controlStyles, "justify-content").at(-1)).toBe("flex-end");
};

const renderPager = (path) => {
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={[`/dashboard/observe/project/${path}`]}>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route
                path={path.split("?")[0]}
                element={
                  <CursorGridPagination
                    page={4}
                    pageSize={25}
                    furthestPage={7}
                    provenNext
                    hasMore
                    rowCount={25}
                    totalCount={200}
                    onPageChange={vi.fn()}
                    onPageSizeChange={vi.fn()}
                  />
                }
              />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  const next = screen.getByRole("button", { name: "Next page" });
  return {
    controls: next.parentElement,
    pager: next.parentElement.parentElement,
    range: screen.getByTestId("pager-range"),
  };
};

const listRoutes = [
  ["traces", "llm-tracing"],
  ["spans", "llm-tracing?tab=spans&selectedTab=spans"],
  ["sessions", "sessions"],
];
const assistantClearance = `max(${theme.spacing(2)}, ${FAB_GUTTER_PB})`;

describe("Observe list pager width", () => {
  it.each(listRoutes)(
    "keeps the %s controls on their own wrapping line below sm",
    (_view, path) => {
      const items = renderPager(path);
      const { controls, pager, range } = items;
      const matching = matchingRules(Object.values(items));
      assertPhoneLayout(items, matching);

      for (const width of [360, 390]) {
        const pagerStyles = selectStyles(matching.get(pager), width);
        const controlStyles = selectStyles(matching.get(controls), width);
        expect(valuesFor(pagerStyles, "flex-wrap").at(-1)).toBe("wrap");
        expect(valuesFor(controlStyles, "flex-basis").at(-1)).toBe("100%");
        expect(valuesFor(controlStyles, "flex-wrap").at(-1)).toBe("wrap");
      }
      expect(getComputedStyle(pager).flexWrap).not.toBe("wrap");
      expect(getComputedStyle(controls).flexWrap).not.toBe("wrap");

      // Verify the scan saw the real component styles, not an empty rule set.
      expect(
        valuesFor(
          selectStyles(matching.get(controls), sm),
          "margin-inline-start",
        ),
      ).toContain("auto");
      expect(
        valuesFor(selectStyles(matching.get(pager), sm), "display"),
      ).toContain("flex");
      expect(
        valuesFor(
          selectStyles(matching.get(range), sm),
          "font-variant-numeric",
        ),
      ).toContain("tabular-nums");

      // A narrow embed may still wrap at these viewport widths, but no rule
      // should force the controls or range onto a full line.
      assertNoForcedLine(items, matching);
    },
  );

  it.each(listRoutes)(
    "reserves clearance beside the %s pager at 768 px without forcing a second row",
    (_view, path) => {
      const items = renderPager(path);
      const { controls, pager } = items;
      const matching = matchingRules(Object.values(items));

      for (const width of [768, 1024, 1280, 1440]) {
        const pagerStyles = selectStyles(matching.get(pager), width);
        const controlStyles = selectStyles(matching.get(controls), width);
        expect(valuesFor(pagerStyles, "padding-inline-end").at(-1)).toBe(
          assistantClearance,
        );
        expect(valuesFor(controlStyles, "flex-basis").at(-1)).not.toBe("100%");
      }
    },
  );

  it("wraps a narrow embed without forcing a full line on a wide viewport", async () => {
    let width = 960;
    const rect = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(() => new DOMRect(0, 0, width, 49));
    try {
      const { controls, pager } = renderPager("llm-tracing");
      expect(getComputedStyle(pager).flexWrap).toBe("nowrap");
      expect(getComputedStyle(controls).flexWrap).toBe("nowrap");

      width = 700;
      fireEvent.resize(window);
      await waitFor(() =>
        expect(getComputedStyle(pager).flexWrap).toBe("wrap"),
      );
      expect(getComputedStyle(controls).flexWrap).toBe("wrap");
      const items = {
        controls,
        pager,
        range: screen.getByTestId("pager-range"),
      };
      const matching = matchingRules(Object.values(items));
      assertNoForcedLine(items, matching);

      width = 960;
      fireEvent.resize(window);
      await waitFor(() =>
        expect(getComputedStyle(controls).flexWrap).toBe("nowrap"),
      );
      expect(getComputedStyle(pager).flexWrap).toBe("nowrap");
    } finally {
      rect.mockRestore();
    }
  });

  it("clears a touch hint from Back", async () => {
    const next = '[aria-label="Next page"]';
    const back = '[aria-label="Previous page"]';
    const hint = document.createElement("div");
    hint.dataset.hint = "falcon-ask-ai";
    document.body.append(hint);
    document.body.style.setProperty("--fa-fab-inset", "56px");
    vi.stubGlobal("innerWidth", 390);
    vi.stubGlobal("innerHeight", 844);
    const rect = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(function () {
        if (this === hint) return new DOMRect(54, 792, 126, 36);
        if (this.matches(`${next}, ${back}`)) {
          const pager = this.parentElement.parentElement;
          const bottom = 844 - Number.parseFloat(pager.style.paddingBottom);
          return new DOMRect(
            this.matches(next) ? 257 : 90,
            bottom - 32,
            63,
            32,
          );
        }
        if (this.querySelector(`:scope > ${next}`)) {
          return new DOMRect(90, 800, 233, 32);
        }
        if (this.querySelector(next)) return new DOMRect(0, 0, 390, 844);
        return new DOMRect();
      });
    try {
      const { controls, pager } = renderPager("llm-tracing");
      const previous = screen.getByRole("button", { name: "Previous page" });
      expect(previous.getBoundingClientRect().bottom).toBeLessThanOrEqual(
        hint.getBoundingClientRect().top - 4,
      );
      expect(controls.style.paddingInlineEnd).toBe("");

      hint.hidden = true;
      await waitFor(() => expect(pager.style.paddingBottom).toBe("8px"));
    } finally {
      rect.mockRestore();
      vi.unstubAllGlobals();
      document.body.style.removeProperty("--fa-fab-inset");
      hint.remove();
    }
  });
});
