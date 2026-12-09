import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import React from "react";
import { render, screen, fireEvent, act } from "src/utils/test-utils";
import ObserveTabBar from "../ObserveTabBar";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";
import { rulesOf } from "src/utils/__tests__/styleRules";

// jsdom has no layout engine, so these pin the DOM and CSS that keep the
// Save view popover and the applied saved-view tab in view at 1440 and on a
// 390px phone: the create-view button sits outside the scrolling tab strip,
// the popover paper is never wider than the screen, the applied tab is
// scrolled back into the strip's window whenever the tabs or the strip
// change size after the first paint (web fonts arriving, the toolbar
// portalling in), its long name ends in an ellipsis with the full name on
// hover, and its close (x) shows without a hover so a phone can tap it.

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

const LONG_NAME = "Customer support escalations Q3 review";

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

const tabOf = (key) => document.querySelector(`[data-observe-tab="${key}"]`);

describe("Save view popover and the applied saved-view tab stay in view", () => {
  const RealResizeObserver = globalThis.ResizeObserver;
  let observers = [];

  beforeEach(() => {
    mockSavedViewsList = [];
    observers = [];
    // Records what each observer watches, so a test can report a resize.
    globalThis.ResizeObserver = class {
      constructor(callback) {
        this.callback = callback;
        this.targets = new Set();
        observers.push(this);
      }

      observe(el) {
        this.targets.add(el);
      }

      unobserve(el) {
        this.targets.delete(el);
      }

      disconnect() {
        this.targets.clear();
      }
    };
  });

  afterEach(() => {
    globalThis.ResizeObserver = RealResizeObserver;
    vi.restoreAllMocks();
  });

  it("keeps the create-view button outside the scrolling tab strip, so the popover opens under a button in view", () => {
    mockSavedViewsList = [
      { id: "a", name: "Refund spans view", tab_type: "spans" },
    ];
    renderBar("view-a");
    const strip = document.querySelector("[data-observe-tab-strip]");
    expect(strip).not.toBeNull();
    expect(getComputedStyle(strip).overflowX).toBe("auto");
    expect(strip).toContainElement(tabOf("view-a"));
    const create = document.querySelector("[data-create-view-btn]");
    expect(create).not.toBeNull();
    expect(strip).not.toContainElement(create);
    // The button never shrinks out of sight beside the strip.
    expect(getComputedStyle(create).flexShrink).toBe("0");

    fireEvent.click(create);
    const paper = screen
      .getByText("Save your current trace view for quick access later.")
      .closest(".MuiPopover-paper");
    expect(paper).not.toBeNull();
    // 320px wide, never wider than the screen less 16px each side, so on a
    // 360px phone it is 328px at most and every field and button stays in.
    const rules = Object.assign({}, ...Object.values(rulesOf(paper)));
    expect(rules.width).toBe("320px");
    expect(rules["max-width"]).toBe("calc(100% - 32px)");
    expect(screen.getByLabelText(/View Name/)).toHaveFocus();
  });

  it("scrolls the applied saved-view tab back into the strip when the tabs grow after the first paint", () => {
    mockSavedViewsList = [
      { id: "a", name: "Errors last week", tab_type: "traces" },
      { id: "b", name: "Refund spans view", tab_type: "spans" },
    ];
    // A 328px strip (a 390px phone) whose applied tab starts at 600px.
    let tabWidth = 153;
    vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
      function rect() {
        const strip = document.querySelector("[data-observe-tab-strip]");
        if (!strip) return box(0, 0);
        if (this === strip) return box(0, 328);
        if (this.dataset?.observeTab === "view-b") {
          const left = 600 - strip.scrollLeft;
          return box(left, left + tabWidth);
        }
        return box(0, 0);
      },
    );
    renderBar("view-b");
    const strip = document.querySelector("[data-observe-tab-strip]");
    expect(strip).not.toBeNull();
    expect(strip.scrollLeft).toBe(600 + 153 - 328);

    // The web fonts arrive and the tab widens by 12px: the strip, its
    // sections or the tab report a resize, and the tab's right edge (with
    // its close) is brought back inside the strip.
    tabWidth = 165;
    const watched = observers.flatMap((o) => [...o.targets]);
    expect(watched).toContain(strip);
    expect(watched).toContain(tabOf("view-b"));
    act(() => {
      observers.forEach((o) => o.targets.size && o.callback([], o));
    });
    expect(strip.scrollLeft).toBe(600 + 165 - 328);
  });

  it("stops watching the strip once the tab bar is gone", () => {
    mockSavedViewsList = [
      { id: "b", name: "Refund spans view", tab_type: "spans" },
    ];
    const { unmount } = renderBar("view-b");
    expect(observers.some((o) => o.targets.size > 0)).toBe(true);
    unmount();
    expect(observers.every((o) => o.targets.size === 0)).toBe(true);
  });

  it("shows the close (x) on the applied saved-view tab without a hover, so a phone can tap it", () => {
    mockSavedViewsList = [
      { id: "a", name: "Errors last week", tab_type: "traces" },
      { id: "b", name: "Refund spans view", tab_type: "spans" },
    ];
    renderBar("view-b");
    const activeClose = tabOf("view-b").querySelector(".close-btn");
    const otherClose = tabOf("view-a").querySelector(".close-btn");
    expect(activeClose).not.toBeNull();
    expect(otherClose).not.toBeNull();
    expect(rulesOf(activeClose).base.opacity).toBe("1");
    // Other saved views keep the x for hover, and it still takes its room,
    // so the tab is as wide either way.
    expect(rulesOf(otherClose).base.opacity).toBe("0");
    expect(rulesOf(activeClose).base["flex-shrink"]).toBe("0");
    expect(rulesOf(otherClose).base["flex-shrink"]).toBe("0");
  });

  it("ends a long applied view name in an ellipsis and keeps the full name on the tab", () => {
    mockSavedViewsList = [{ id: "long", name: LONG_NAME, tab_type: "traces" }];
    renderBar("view-long");
    const label = screen.getByText(LONG_NAME);
    const rules = rulesOf(label).base;
    expect(rules["text-overflow"]).toBe("ellipsis");
    expect(rules["white-space"]).toBe("nowrap");
    expect(rules.overflow).toBe("hidden");
    expect(rules["max-width"]).toBe("200px");
    // The tooltip names the tab with the full name.
    const tab = tabOf("view-long").querySelector(".MuiButtonBase-root");
    expect(tab).toHaveAccessibleName(LONG_NAME);
  });
});
