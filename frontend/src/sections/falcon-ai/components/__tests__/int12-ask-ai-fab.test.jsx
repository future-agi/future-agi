// INT12: one Ask AI button style app-wide. The floating button always reads
// "Ask AI" (sparkle plus label), at every width and with mouse or touch, and
// it keeps its label after the first scroll, so it never changes shape from
// one screen to the next.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import FalconAIFab from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";
import { useHintStore } from "src/sections/common/ux/oneview/Hint";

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

const renderFab = () =>
  render(
    <MemoryRouter initialEntries={["/dashboard/develop"]}>
      <div data-testid="scroller" style={{ overflow: "auto" }} />
      <FalconAIFab />
    </MemoryRouter>,
  );

beforeEach(() => {
  window.localStorage.clear();
  useHintStore.setState({ mounted: [], dismissed: {} });
  useFalconStore.setState({ isSidebarOpen: false });
});
afterEach(cleanup);

describe("one Ask AI button style everywhere", () => {
  it.each([
    ["a wide screen with a mouse", { phone: false, touch: false }],
    ["a wide touch screen", { phone: false, touch: true }],
    ["a phone with a mouse", { phone: true, touch: false }],
    ["a touch phone", { phone: true, touch: true }],
  ])("reads Ask AI on %s", (_label, m) => {
    media(m);
    renderFab();
    const fab = screen.getByRole("button", { name: "Ask AI assistant" });
    expect(fab).toHaveTextContent("Ask AI");
  });

  it("keeps its label after a scroll and a tap", () => {
    media({ phone: true, touch: true });
    renderFab();
    const el = screen.getByTestId("scroller");
    el.scrollTop = 0;
    fireEvent.scroll(el);
    el.scrollTop = 120;
    fireEvent.scroll(el);
    fireEvent.pointerDown(document.body);
    expect(screen.getByText("Ask AI")).toBeInTheDocument();
  });
});
