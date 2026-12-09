// UX9 FAB: on a touch phone the Ask AI label and the sparkle button were two
// fixed objects side by side (a Hint pill at right 60 plus the 40 px disc),
// and together they covered right-aligned values. They are one button now,
// and the footprint it publishes for cards (--fa-fab-inset) is that one
// button's, so a wider labelled button is not left uncovered.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import FalconAIFab, {
  FAB_EDGE_PX,
  FAB_EXTENDED_WIDTH_PX,
  FAB_SIZE_PX,
} from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";
import { useHintStore } from "src/sections/common/ux/oneview/Hint";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { FAB_GUTTER_PX } from "src/sections/common/ux/useFabGutter";
import { relaxesMinWidth } from "src/layouts/dashboard/narrow-routes";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({
    allowed: false,
    isLoading: false,
    isError: false,
  }),
}));

const media = ({ phone = false, touch = false } = {}) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: /pointer:\s*coarse/.test(query)
      ? touch
      : phone && /max-width/.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

const renderFab = (path = "/dashboard/develop") =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <div data-testid="scroller" style={{ overflow: "auto" }} />
      <FalconAIFab />
    </MemoryRouter>,
  );

// Every element the launcher draws with position: fixed.
const fixedElements = (container) =>
  [...container.querySelectorAll("*")].filter(
    (el) => window.getComputedStyle(el).position === "fixed",
  );

const inset = () =>
  Number.parseFloat(document.body.style.getPropertyValue("--fa-fab-inset"));

const launcher = () =>
  screen.getByRole("button", { name: /^Ask (the )?AI assistant$/ });

beforeEach(() => {
  window.localStorage.clear();
  useHintStore.setState({ mounted: [], dismissed: {} });
  useFalconStore.setState({ isSidebarOpen: false });
  useShortcutStore.getState().setPaletteOpen(false);
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("one floating Ask AI control on a touch phone", () => {
  it("draws a single fixed element, the button itself", () => {
    media({ phone: true, touch: true });
    const { container } = renderFab();
    const fixed = fixedElements(container);
    expect(fixed).toHaveLength(1);
    expect(fixed[0]).toBe(launcher());
  });

  it("carries the Ask AI label inside the button, with no tip close control", () => {
    media({ phone: true, touch: true });
    renderFab();
    expect(launcher()).toHaveTextContent("Ask AI");
    expect(launcher()).toHaveClass("MuiFab-extended");
    expect(document.querySelector('[data-hint="falcon-ask-ai"]')).toBeNull();
    expect(screen.queryByLabelText("Got it · hide this tip")).toBeNull();
  });

  it("is not replaced by another page tip that mounted first", () => {
    media({ phone: true, touch: true });
    useHintStore.setState({
      mounted: [{ id: "some-page-tip", token: -1, content: "Page tip" }],
      dismissed: {},
    });
    renderFab();
    expect(launcher()).toHaveTextContent("Ask AI");
  });

  it("keeps its Ask AI label after the first scroll (one style, INT12)", () => {
    media({ phone: true, touch: true });
    const { container } = renderFab();
    const el = screen.getByTestId("scroller");
    el.scrollTop = 0;
    fireEvent.scroll(el);
    expect(launcher()).toHaveTextContent("Ask AI");
    expect(launcher()).toHaveClass("MuiFab-extended");
    expect(fixedElements(container)).toHaveLength(1);
  });

  it("keeps its label after a tap anywhere on the page", () => {
    media({ phone: true, touch: true });
    renderFab();
    fireEvent.pointerDown(screen.getByTestId("scroller"));
    expect(launcher()).toHaveTextContent("Ask AI");
    expect(launcher()).toHaveClass("MuiFab-extended");
  });

  it("names the labelled button with the words it shows", () => {
    media({ phone: true, touch: true });
    renderFab();
    expect(launcher()).toHaveAccessibleName("Ask AI assistant");
    fireEvent.scroll(screen.getByTestId("scroller"));
    expect(launcher()).toHaveAccessibleName("Ask AI assistant");
  });

  it("keeps one fixed element on a wide screen as well", () => {
    media({ phone: false, touch: false });
    const { container } = renderFab();
    expect(fixedElements(container)).toHaveLength(1);
    expect(launcher()).toHaveTextContent("Ask AI");
  });
});

describe("one footprint for the button", () => {
  it("matches the labelled button height and edge to the shared gutter", () => {
    expect(FAB_SIZE_PX).toBe(40);
    expect(FAB_EDGE_PX).toBe(16);
    expect(FAB_GUTTER_PX).toBe(FAB_SIZE_PX + FAB_EDGE_PX);
    media({ phone: false });
    renderFab();
    const style = window.getComputedStyle(launcher());
    // The labelled button: at least the extended width, the disc's height.
    expect(Number.parseFloat(style.minWidth)).toBeGreaterThanOrEqual(
      FAB_EXTENDED_WIDTH_PX,
    );
    expect(style.height).toBe(`${FAB_SIZE_PX}px`);
    expect(style.bottom).toBe(`${FAB_EDGE_PX}px`);
  });

  it("publishes an inset that clears the labelled button's full width", () => {
    media({ phone: true, touch: true });
    renderFab();
    const style = window.getComputedStyle(launcher());
    const right = Number.parseFloat(style.right);
    const minWidth = Number.parseFloat(style.minWidth);
    expect(minWidth).toBeGreaterThanOrEqual(96);
    expect(inset()).toBeGreaterThanOrEqual(right + minWidth);
    expect(inset()).toBe(112);
  });

  it("keeps the labelled inset after a scroll (the label stays)", () => {
    media({ phone: true, touch: true });
    renderFab();
    expect(inset()).toBe(112);
    fireEvent.scroll(screen.getByTestId("scroller"));
    expect(launcher()).toBeInTheDocument();
    expect(inset()).toBe(112);
  });

  it("grows the inset when the actual button exceeds the default width", () => {
    media({ phone: true, touch: true });
    const width = vi.spyOn(HTMLElement.prototype, "offsetWidth", "get");
    width.mockReturnValue(132);
    let onResize;
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(callback) {
          onResize = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    renderFab();
    expect(inset()).toBe(148);
    width.mockReturnValue(144);
    act(() => onResize());
    expect(inset()).toBe(160);
  });

  it("keeps the bottom gutter at the button's height plus its edge", () => {
    media({ phone: true, touch: true });
    renderFab();
    expect(document.body.style.getPropertyValue("--fa-fab-gutter")).toBe(
      `${FAB_SIZE_PX + FAB_EDGE_PX}px`,
    );
  });
});

describe("leaderboards keep the floating button", () => {
  it("leaderboard routes are not narrow routes, so the launcher is not docked", () => {
    const path = "/dashboard/develop/leaderboards/lb-1";
    expect(relaxesMinWidth(path)).toBe(false);
    expect(relaxesMinWidth("/dashboard/develop/leaderboards")).toBe(false);
    media({ phone: true, touch: true });
    const { container } = renderFab(path);
    expect(launcher()).toBeInTheDocument();
    expect(fixedElements(container)).toHaveLength(1);
  });
});
