// The launcher shows its "Ask AI" label inside the one floating button (not
// a second pill beside it) on every screen and after a scroll or tap (one
// style app-wide, INT12), and it publishes its footprint as --fa-fab-inset
// for cards and list rows.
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
import { useHintStore } from "src/sections/common/ux/oneview/Hint";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";

vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({
    allowed: false,
    isLoading: false,
    isError: false,
  }),
}));

// "Ask AI assistant": the button always carries its Ask AI label.
const LAUNCHER = "Ask AI assistant";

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
const scrollBy = (a, b) => {
  const el = screen.getByTestId("scroller");
  el.scrollTop = a;
  fireEvent.scroll(el);
  el.scrollTop = b;
  fireEvent.scroll(el);
};

beforeEach(() => {
  window.localStorage.clear();
  useHintStore.setState({ mounted: [], dismissed: {} });
  useFalconStore.setState({ isSidebarOpen: false });
  useShortcutStore.getState().setPaletteOpen(false);
});
afterEach(cleanup);

describe("Ask AI label on the button", () => {
  it("shows inside the one button on a touch phone", () => {
    media({ phone: true, touch: true });
    renderFab();
    expect(screen.getByRole("button", { name: LAUNCHER })).toHaveTextContent(
      "Ask AI",
    );
    expect(screen.getByText("Ask AI")).toBeVisible();
  });

  it("is shown with a mouse too (one style, INT12)", () => {
    media({ phone: true, touch: false });
    renderFab();
    expect(screen.getByText("Ask AI")).toBeInTheDocument();
  });

  it("is shown on a wide touch screen too", () => {
    media({ phone: false, touch: true });
    renderFab();
    expect(screen.getByText("Ask AI")).toBeInTheDocument();
  });

  it("stays after the first scroll and on the next visit", () => {
    media({ phone: true, touch: true });
    const first = renderFab();
    scrollBy(0, 120);
    expect(screen.getByText("Ask AI")).toBeInTheDocument();
    first.unmount();
    useHintStore.setState({ mounted: [], dismissed: {} });
    renderFab();
    expect(screen.getByText("Ask AI")).toBeInTheDocument();
  });

  it("opens the assistant page when tapped without dismissing the label on later visits", () => {
    media({ phone: true, touch: true });
    const first = renderFab();
    fireEvent.click(screen.getByLabelText(LAUNCHER));
    expect(screen.queryByText("Ask AI")).toBeNull();
    first.unmount();
    renderFab();
    expect(screen.getByRole("button", { name: LAUNCHER })).toHaveTextContent(
      "Ask AI",
    );
  });

  it("still shows the button when storage is blocked", () => {
    media({ phone: true, touch: true });
    const spy = vi
      .spyOn(Storage.prototype, "setItem")
      .mockImplementation(() => {
        throw new Error("blocked");
      });
    renderFab();
    expect(() => act(() => scrollBy(0, 120))).not.toThrow();
    expect(screen.getByLabelText(LAUNCHER)).toBeInTheDocument();
    spy.mockRestore();
  });
});

describe("button footprint variable", () => {
  it("publishes --fa-fab-inset on a phone while the button shows", () => {
    media({ phone: true });
    renderFab();
    // The labelled button's footprint (it always carries Ask AI).
    expect(document.body.style.getPropertyValue("--fa-fab-inset")).toBe(
      "112px",
    );
  });

  it("is 0px on a wide screen", () => {
    media({ phone: false });
    renderFab();
    expect(document.body.style.getPropertyValue("--fa-fab-inset")).toBe("0px");
  });

  it("is cleared when the button is not drawn", () => {
    media({ phone: true });
    useFalconStore.setState({ isSidebarOpen: true });
    renderFab();
    expect(document.body.style.getPropertyValue("--fa-fab-inset")).toBe("0px");
  });
});
