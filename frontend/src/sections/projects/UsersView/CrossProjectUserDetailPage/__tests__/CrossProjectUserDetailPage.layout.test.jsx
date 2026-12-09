/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import { Route, Routes } from "react-router-dom";
import { render, screen } from "src/utils/test-utils";

// jsdom has no layout engine, so these only pin the CSS that keeps the user
// page's view tabs clear of the toolbar portalled beside them. On the Trace
// tab the toolbar is at its widest (Trace/Spans toggle, search, Bookmarked),
// and a toolbar that cannot shrink crushed the tab bar until its tabs sat
// under the toolbar. The page now lays the row out like ObserveTabBar. The
// real proof is e2e/flows/observe/saved-view-preset-dates.spec.ts
// (OBS-E2E-050), which clicks each saved view's tab in a browser.

const { setActiveViewConfig, getViewConfig } = vi.hoisted(() => ({
  setActiveViewConfig: vi.fn(),
  getViewConfig: vi.fn(() => ({})),
}));

let mockSavedViewsList = [];
vi.mock("src/sections/project/context/ObserveHeaderContextProvider", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({ setActiveViewConfig, getViewConfig }),
}));
vi.mock("src/api/project/saved-views", () => ({
  SAVED_VIEWS_KEY: "saved-views",
  useGetWorkspaceSavedViews: () => ({
    data: { custom_views: mockSavedViewsList },
  }),
  useCreateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useDeleteWorkspaceSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQueryClient: () => ({ getQueryData: () => undefined }),
}));
vi.mock("src/components/traceDetail/SaveViewDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/observe-tabs/FixedTab", () => ({
  default: ({ label }) => <button type="button">{label}</button>,
}));
vi.mock("src/components/observe-tabs/CustomViewTab", () => ({
  default: ({ view }) => <button type="button">{view.name}</button>,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/projects/LLMTracing/LLMTracingView", () => ({
  default: () => <div data-testid="user-traces-view" />,
}));
vi.mock("src/sections/projects/SessionsView/Sessions-view", () => ({
  default: () => <div data-testid="user-sessions-view" />,
}));

import CrossProjectUserDetailPage from "../CrossProjectUserDetailPage";

const PRESETS = ["Today", "Yesterday", "7D", "30D", "3M", "6M", "12M"];

const renderTraceTab = () => {
  window.history.replaceState(
    null,
    "",
    "/dashboard/users/bob?userTab=traces&selectedTab=trace",
  );
  return render(
    <HelmetProvider>
      <Routes>
        <Route
          path="/dashboard/users/:userId"
          element={<CrossProjectUserDetailPage />}
        />
      </Routes>
    </HelmetProvider>,
  );
};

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

// The toolbar's wrapper, the row holding it, and the tab bar beside it.
const rowParts = () => {
  const right = document.getElementById("observe-toolbar-slot").parentElement;
  return {
    right,
    row: right.parentElement,
    tabBar: right.previousElementSibling,
  };
};

const scrollerOf = (label) => {
  let el = screen.getByRole("button", { name: label });
  while (el && getComputedStyle(el).overflowX !== "auto") el = el.parentElement;
  if (!el) throw new Error("saved-view scroller not found");
  return el;
};

describe("CrossProjectUserDetailPage keeps the view tabs clear of the toolbar", () => {
  beforeEach(() => {
    mockSavedViewsList = [...PRESETS, "Custom"].map((name, idx) => ({
      id: `v${idx}`,
      name,
      config: { sub_tab: "traces" },
    }));
  });

  it("stops wrapping the row from md up and lets the toolbar shrink to its content floor", () => {
    renderTraceTab();
    const { right, row } = rowParts();
    const rowRules = rulesFor(row);
    expect(rowRules.media).toMatch(
      /@media\(min-width:0px\)\{[^}]*flex-wrap:wrap/,
    );
    expect(rowRules.media).toMatch(
      /@media\(min-width:900px\)\{[^}]*flex-wrap:nowrap/,
    );
    expect(rulesFor(right).media).toMatch(
      /@media\(min-width:900px\)\{[^}]*min-width:min-content/,
    );
    const style = getComputedStyle(right);
    expect(style.flexShrink).toBe("1");
    expect(style.marginLeft).toBe("auto");
  });

  it("never lets the tab bar shrink below its own tabs", () => {
    renderTraceTab();
    const { tabBar } = rowParts();
    expect(tabBar).toContainElement(
      screen.getByRole("button", { name: "Sessions" }),
    );
    // A zero floor let a wide toolbar crush the bar until its tabs spilled
    // under the toolbar; the bar now keeps its content size as its floor.
    expect(rulesFor(tabBar).base).not.toMatch(/min-width:0(px)?[;}]/);
  });

  it("keeps a 160px saved-view scroller from md up and 80px below", () => {
    renderTraceTab();
    const { tabBar } = rowParts();
    const scroller = scrollerOf("Custom");
    expect(tabBar).toContainElement(scroller);
    for (const name of PRESETS) {
      expect(scroller).toContainElement(screen.getByRole("button", { name }));
    }
    const { base, media } = rulesFor(scroller);
    // MUI emits the xs value under a min-width:0px query, not as a base rule.
    expect(base).not.toContain("min-width:160px");
    expect(media).toMatch(/@media\(min-width:0px\)\{[^}]*min-width:80px/);
    expect(media).toMatch(/@media\(min-width:900px\)\{[^}]*min-width:160px/);
  });
});
