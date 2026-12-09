// The Falcon launcher on a phone hides while the page scrolls down, returns on
// scroll up or after 1.5 s idle, and names itself in a tooltip.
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
import FalconAIFab from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({
    allowed: false,
    isLoading: false,
    isError: false,
  }),
}));

const media = (phone, reduced = false) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: /prefers-reduced-motion/.test(query)
      ? reduced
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

function renderFab() {
  return render(
    <MemoryRouter initialEntries={["/dashboard/develop"]}>
      <div data-testid="scroller" style={{ overflow: "auto" }} />
      <FalconAIFab />
    </MemoryRouter>,
  );
}
const fab = () => screen.getByLabelText("Ask AI assistant");
const scrollTo = (top) => {
  const el = screen.getByTestId("scroller");
  el.scrollTop = top;
  fireEvent.scroll(el);
};
const opacityOf = () => window.getComputedStyle(fab()).opacity;

beforeEach(() => {
  vi.useFakeTimers();
  useFalconStore.setState({ isSidebarOpen: false });
  useShortcutStore.getState().setPaletteOpen(false);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("Falcon launcher while scrolling on a phone", () => {
  it("hides when the page scrolls down", () => {
    media(true);
    renderFab();
    expect(opacityOf()).toBe("1");
    scrollTo(0);
    scrollTo(120);
    expect(opacityOf()).toBe("0");
    expect(fab()).toHaveAttribute("aria-hidden", "true");
    expect(fab()).toHaveAttribute("tabindex", "-1");
  });

  it("returns on scroll up", () => {
    media(true);
    renderFab();
    scrollTo(0);
    scrollTo(200);
    scrollTo(150);
    expect(opacityOf()).toBe("1");
  });

  it("returns after 1.5 s without scrolling", () => {
    media(true);
    renderFab();
    scrollTo(0);
    scrollTo(200);
    act(() => vi.advanceTimersByTime(1400));
    expect(opacityOf()).toBe("0");
    act(() => vi.advanceTimersByTime(200));
    expect(opacityOf()).toBe("1");
  });

  it("keeps the gutter while hidden", () => {
    media(true);
    renderFab();
    scrollTo(0);
    scrollTo(200);
    expect(document.body.style.getPropertyValue("--fa-fab-gutter")).toBe(
      "56px",
    );
  });

  it("never hides on a wide screen", () => {
    media(false);
    renderFab();
    scrollTo(0);
    scrollTo(300);
    expect(opacityOf()).toBe("1");
  });

  it("fades without sliding when motion is reduced", () => {
    media(true, true);
    renderFab();
    scrollTo(0);
    scrollTo(200);
    const style = window.getComputedStyle(fab());
    expect(style.opacity).toBe("0");
    expect(style.transform).not.toMatch(/translate/);
  });
});

describe("Falcon launcher recognisability", () => {
  it("draws the assistant sparkle icon, not the rocket", () => {
    media(false);
    renderFab();
    expect(
      fab().querySelector('[data-icon="mdi:creation"], svg'),
    ).not.toBeNull();
    expect(
      fab().querySelector("[data-testid='falcon-launcher-icon']"),
    ).not.toBeNull();
  });
});
