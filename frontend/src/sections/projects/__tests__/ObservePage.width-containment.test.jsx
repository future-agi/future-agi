import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

// jsdom has no layout engine, so these pin the CSS that stops a wide child from
// widening the page (e2e/flows/observe/tracing-layout-laptop.spec.ts measures
// the real layout): the page, its header and tab rows and its content box all
// may shrink below their content, and the content box scrolls on its own.

vi.mock("../../project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => ({
    headerConfig: {},
    setActiveViewConfig: vi.fn(),
  }),
}));
vi.mock("../ObserveHeader", () => ({
  default: () => <div>observe header</div>,
}));
vi.mock("src/components/observe-tabs", () => ({
  ObserveTabBar: () => <div>observe tab bar</div>,
  ViewConfigModal: () => null,
  TabContextMenu: () => null,
}));
vi.mock("../LLMTracing/tabStore", () => ({
  useTabStoreShallow: () => ({
    createModalOpen: false,
    editModalView: null,
    contextMenuAnchor: null,
    closeCreateModal: vi.fn(),
    closeContextMenu: vi.fn(),
    startRenaming: vi.fn(),
  }),
  resetTabStore: vi.fn(),
}));
vi.mock("../LLMTracing/states", () => ({ resetTraceGridStore: vi.fn() }));
vi.mock("../SessionsView/ReplaySessions/store", () => ({
  resetReplaySessionsStore: vi.fn(),
  resetSessionsGridStore: vi.fn(),
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: undefined }),
}));
vi.mock("src/api/project/saved-views", () => ({
  SAVED_VIEWS_KEY: "saved-views",
  useGetSavedViews: () => ({ data: undefined }),
}));
vi.mock("../ReplayDrawer/ReplayDrawer", () => ({
  default: () => <div>replay drawer</div>,
}));

import Main from "src/layouts/dashboard/main";
import { FAB_GUTTER_PB } from "src/sections/common/ux/useFabGutter";
import ObservePage from "../ObservePage";

const renderPage = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/dashboard/observe/proj-1/llm-tracing"]}>
        <Main>
          <Routes>
            <Route
              path="/dashboard/observe/:observeId"
              element={<ObservePage />}
            >
              <Route path="llm-tracing" element={<div>wide table</div>} />
            </Route>
          </Routes>
        </Main>
      </MemoryRouter>
    </QueryClientProvider>,
  );

const css = (el, prop) => getComputedStyle(el).getPropertyValue(prop);
const zero = /^(0|0px)$/;

describe("ObservePage keeps a wide child inside the window", () => {
  it("lets the page and its header and tab rows shrink below their content", () => {
    renderPage();
    const header = screen.getByText("observe header").closest(".MuiPaper-root");
    const tabs = screen.getByText("observe tab bar").closest(".MuiPaper-root");
    const page = header.parentElement;
    expect(tabs.parentElement).toBe(page);
    expect(css(page, "min-width")).toMatch(zero);
    expect(css(page, "max-width")).toBe("100%");
    expect(css(header, "min-width")).toMatch(zero);
    expect(css(tabs, "min-width")).toMatch(zero);
  });

  it("scrolls a wide table inside its own content box", () => {
    renderPage();
    const content = screen.getByText("wide table").parentElement;
    expect(css(content, "overflow")).toBe("auto");
    expect(css(content, "min-width")).toMatch(zero);
    expect(css(content, "min-height")).toMatch(zero);
  });

  // The trace drawer from the list sat over the grid and the tabs, cutting a
  // Status pill and a tab at its edge. The page pads its right side by the
  // width the open drawer publishes (none when closed), so they reflow.
  it("reserves the open trace drawer's width on its right", () => {
    renderPage();
    const page = screen
      .getByText("observe header")
      .closest(".MuiPaper-root").parentElement;
    const sheetRules = [
      ...Array.from(document.querySelectorAll("style")).map(
        (el) => el.textContent || "",
      ),
      ...Array.from(document.styleSheets).flatMap((sheet) =>
        Array.from(sheet.cssRules ?? []).map((rule) => rule.cssText),
      ),
    ]
      .join("}")
      .replace(/\s+/g, "")
      .split("}");
    const rules = sheetRules.filter((rule) =>
      Array.from(page.classList).some((c) => rule.includes(`.${c}{`)),
    );
    expect(rules.join("}")).toContain(
      "padding-right:var(--fa-trace-drawer-inset,0px)",
    );
  });
});

it("fits the trace scroller in the dashboard area above Ask AI", () => {
  renderPage();
  const content = screen.getByText("wide table").parentElement;
  const page = content.parentElement;
  expect(css(page.closest("main"), "padding-bottom")).toBe(FAB_GUTTER_PB);
  expect(css(page, "flex-grow")).toBe("1");
  expect(css(page, "min-height")).toMatch(zero);
  expect(css(content, "overflow")).toBe("auto");
});
