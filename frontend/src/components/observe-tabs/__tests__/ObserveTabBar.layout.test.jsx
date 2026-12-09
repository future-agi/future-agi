import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { render, screen } from "src/utils/test-utils";
import ObserveTabBar from "../ObserveTabBar";
import InputOutputSearch from "src/sections/projects/LLMTracing/InputOutputSearch";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";
import { rulesOf } from "src/utils/__tests__/styleRules";

// jsdom has no layout engine, so these pin the CSS and DOM that keep the tab
// bar inside the content width at 1440 and on a 390px phone: the row wraps
// (the toolbar drops under the tabs when both do not fit), the fixed and
// saved-view tabs share one strip that scrolls inside itself with the
// create-view button pinned beside it, from lg the fixed tabs stay pinned
// while only the saved views scroll, the applied tab is scrolled into view
// inside that strip, and the search field has a smaller basis at md.

let mockSavedViewsList = [];
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({ data: { custom_views: mockSavedViewsList } }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
  getOwnViewNames: () => [],
}));

const renderBar = (activeTab = "traces") =>
  render(
    <ObserveHeaderContext.Provider
      value={{
        headerConfig: {},
        setHeaderConfig: () => {},
        activeViewConfig: null,
        setActiveViewConfig: () => {},
        registerGetViewConfig: () => {},
        getViewConfig: () => ({}),
      }}
    >
      <ObserveTabBar
        projectId="p1"
        activeTab={activeTab}
        onTabChange={() => {}}
      />
    </ObserveHeaderContext.Provider>,
  );

// Every CSS rule emotion inserted, as text (style tags or CSSOM rules).
const cssText = () =>
  Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules ?? []))
    .map((rule) => rule.cssText.replace(/\s+/g, ""))
    .join("\n");

// The declarations that apply to `el` by one of its classes, outside and
// inside a min-width media query.
const rulesFor = (el) => {
  const css = cssText();
  const classes = Array.from(el.classList).map((c) => `.${c}`);
  const base = [];
  const media = [];
  for (const line of css.split("\n")) {
    const hit = classes.some((c) => line.includes(`${c}{`));
    if (!hit) continue;
    if (line.startsWith("@media")) media.push(line);
    else base.push(line);
  }
  return { base: base.join(""), media: media.join("") };
};

// The nearest ancestor of `el` that scrolls sideways.
const scrollerAbove = (el) => {
  let node = el.parentElement;
  while (node && getComputedStyle(node).overflowX !== "auto")
    node = node.parentElement;
  return node;
};

describe("ObserveTabBar fits the content width at 1440 and on a phone", () => {
  beforeEach(() => {
    mockSavedViewsList = [];
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("wraps the toolbar under the tabs at every width instead of widening the page", () => {
    renderBar();
    const right = document.getElementById("observe-toolbar-slot").parentElement;
    const outer = right.parentElement;
    const outerRules = rulesFor(outer);
    // Wraps at every width: never a nowrap rule from md up.
    expect(`${outerRules.base}${outerRules.media}`).toMatch(/flex-wrap:wrap/);
    expect(outerRules.media).not.toMatch(/flex-wrap:nowrap/);
    // The toolbar has no content floor wider than the row.
    const rightRules = rulesFor(right);
    expect(rightRules.media).not.toMatch(/min-width:min-content/);
    const style = getComputedStyle(right);
    expect(style.minWidth).toBe("0");
    expect(style.maxWidth).toBe("100%");
    expect(style.marginLeft).toBe("auto");
    // The slot the toolbar portals into may shrink with it.
    const slot = getComputedStyle(
      document.getElementById("observe-toolbar-slot"),
    );
    expect(slot.minWidth).toBe("0");
    expect(slot.maxWidth).toBe("100%");
  });

  it("keeps the fixed and saved-view tabs in one strip that scrolls inside itself, with the create-view button beside it", () => {
    mockSavedViewsList = [
      { id: "saved", name: "Saved traces", tab_type: "traces" },
    ];
    renderBar();
    const traceTab = screen.getByRole("button", { name: "Trace" });
    const strip = scrollerAbove(traceTab);
    expect(strip).not.toBeNull();
    expect(strip).toContainElement(screen.getByText("Saved traces"));
    expect(getComputedStyle(strip).minWidth).toBe("0");
    const create = document.querySelector("[data-create-view-btn]");
    expect(strip).not.toContainElement(create);
    // The tabs side of the row can shrink below its content.
    const right = document.getElementById("observe-toolbar-slot").parentElement;
    const left = right.previousElementSibling;
    expect(left).toContainElement(strip);
    expect(getComputedStyle(left).minWidth).toBe("0");
    expect(getComputedStyle(left).maxWidth).toBe("100%");
  });

  it("from lg keeps the fixed tabs pinned and scrolls only the saved views, below lg the whole strip scrolls", () => {
    mockSavedViewsList = [
      { id: "saved", name: "Saved traces", tab_type: "traces" },
    ];
    renderBar();
    const custom = screen
      .getByText("Saved traces")
      .closest("[data-custom-section]");
    expect(custom).not.toBeNull();
    const fixed = screen
      .getByRole("button", { name: "Trace" })
      .closest("[data-fixed-section]");
    expect(fixed).not.toBeNull();
    expect(custom).not.toContainElement(fixed);
    expect(scrollerAbove(custom)).toContainElement(fixed);
    expect(rulesOf(fixed).base["flex-shrink"]).toBe("0");
    const rules = rulesOf(custom);
    // Below lg the saved views keep their width and scroll with the strip.
    expect(rules.base["flex-shrink"]).toBe("0");
    expect(rules.base["overflow-x"]).toBe("visible");
    // From lg they shrink into the room left beside the fixed tabs and
    // scroll sideways inside their own section.
    const lg = rules["@media(min-width:1200px)"];
    expect(lg["flex-shrink"]).toBe("1");
    expect(lg["min-width"]).toBe("0");
    expect(lg["overflow-x"]).toBe("auto");
  });

  it("scrolls the applied saved-view tab into view inside the saved-view section when that section scrolls", () => {
    mockSavedViewsList = [
      { id: "a", name: "Slow traces", tab_type: "traces" },
      { id: "b", name: "Refund questions", tab_type: "spans" },
    ];
    // From lg: a 1000px strip, the saved-view section at 600-1000px beside
    // the pinned fixed tabs, and the applied tab laid out at 1200-1360px.
    const realStyle = window.getComputedStyle;
    vi.spyOn(window, "getComputedStyle").mockImplementation((el, ...rest) => {
      const style = realStyle(el, ...rest);
      if (!el.hasAttribute?.("data-custom-section")) return style;
      return new Proxy(style, {
        get: (target, key) => {
          if (key === "overflowX") return "auto";
          const value = target[key];
          return typeof value === "function" ? value.bind(target) : value;
        },
      });
    });
    const box = (left, right) => ({
      left,
      right,
      x: left,
      width: right - left,
      top: 0,
      bottom: 26,
      y: 0,
      height: 26,
      toJSON: () => ({}),
    });
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
      function rect() {
        const strip = document.querySelector("[data-observe-tab-strip]");
        const custom = document.querySelector("[data-custom-section]");
        if (!strip || !custom) return box(0, 0);
        if (this === strip) return box(0, 1000);
        const shift = strip.scrollLeft;
        if (this === custom) return box(600 - shift, 1000 - shift);
        if (this.dataset?.observeTab === "view-b") {
          const left = 1200 - shift - custom.scrollLeft;
          return box(left, left + 160);
        }
        return box(0, 0);
      },
    );
    renderBar("view-b");
    const custom = document.querySelector("[data-custom-section]");
    const strip = document.querySelector("[data-observe-tab-strip]");
    expect(custom).not.toBeNull();
    expect(strip).not.toBeNull();
    // The section scrolls the tab's right edge (1360) to its own (1000); the
    // strip, and with it the fixed tabs, does not move.
    expect(custom.scrollLeft).toBe(360);
    expect(strip.scrollLeft).toBe(0);
  });

  it("scrolls the applied saved-view tab into view inside the strip", () => {
    mockSavedViewsList = [
      { id: "a", name: "Slow traces", tab_type: "traces" },
      { id: "b", name: "Refund questions", tab_type: "spans" },
    ];
    // A 358px wide strip whose applied tab sits at 600-760px.
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
      function rect() {
        const box = (left, right) => ({
          left,
          right,
          x: left,
          width: right - left,
          top: 0,
          bottom: 26,
          y: 0,
          height: 26,
          toJSON: () => ({}),
        });
        if (getComputedStyle(this).overflowX === "auto") return box(0, 358);
        const text = this.textContent ?? "";
        if (text.includes("Refund questions") && !text.includes("Slow traces"))
          return box(600, 760);
        return box(0, 0);
      },
    );
    renderBar("view-b");
    const strip = scrollerAbove(screen.getByText("Refund questions"));
    expect(strip).not.toBeNull();
    // The tab's right edge (760) lands inside the strip's 358px window.
    expect(strip.scrollLeft).toBe(760 - 358);
  });
});

describe("InputOutputSearch has a smaller basis at md", () => {
  it("is 140px wide from md and 240px from lg, and still shrinks to 140px", () => {
    render(<InputOutputSearch value="" onChange={() => {}} />);
    const field = screen
      .getByLabelText("Search input or output")
      .closest(".MuiTextField-root");
    const { media } = rulesFor(field);
    expect(media).toMatch(/@media\(min-width:900px\)\{[^}]*width:140px/);
    expect(media).toMatch(/@media\(min-width:1200px\)\{[^}]*width:240px/);
    const style = getComputedStyle(field);
    expect(style.flexShrink).toBe("1");
    expect(style.minWidth).toBe("140px");
  });
});
