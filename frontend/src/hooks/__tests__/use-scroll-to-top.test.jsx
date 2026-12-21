import React from "react";
import { act, cleanup, render } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { scrollPageToTop, useScrollToTop } from "../use-scroll-to-top";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function ScrollHarness({ onReady }) {
  useScrollToTop();
  const navigate = useNavigate();
  React.useEffect(() => {
    onReady(navigate);
  }, [navigate, onReady]);
  return (
    <main data-testid="dashboard-main">
      <Routes>
        <Route path="/page-a" element={<div>Page A</div>} />
        <Route path="/page-b" element={<div>Page B</div>} />
      </Routes>
    </main>
  );
}

describe("useScrollToTop", () => {
  it("resets both window and scrollable <main> container to top on route change", () => {
    const windowScrollSpy = vi
      .spyOn(window, "scrollTo")
      .mockImplementation(() => {});
    let navigateFn;

    const { getByTestId } = render(
      <MemoryRouter initialEntries={["/page-a"]}>
        <ScrollHarness
          onReady={(fn) => {
            navigateFn = fn;
          }}
        />
      </MemoryRouter>,
    );

    const mainEl = getByTestId("dashboard-main");
    mainEl.scrollTop = 420;
    mainEl.scrollLeft = 16;

    windowScrollSpy.mockClear();

    act(() => {
      navigateFn("/page-b");
    });

    expect(windowScrollSpy).toHaveBeenCalledWith(0, 0);
    expect(mainEl.scrollTop).toBe(0);
    expect(mainEl.scrollLeft).toBe(0);
  });

  it("scrollPageToTop calls scrollTo(0, 0) on <main> when available", () => {
    const windowScrollSpy = vi
      .spyOn(window, "scrollTo")
      .mockImplementation(() => {});
    const mainEl = document.createElement("main");
    mainEl.scrollTop = 250;
    const mainScrollSpy = vi.fn();
    mainEl.scrollTo = mainScrollSpy;
    document.body.appendChild(mainEl);

    try {
      scrollPageToTop();
      expect(windowScrollSpy).toHaveBeenCalledWith(0, 0);
      expect(mainScrollSpy).toHaveBeenCalledWith(0, 0);
      expect(mainEl.scrollTop).toBe(0);
    } finally {
      document.body.removeChild(mainEl);
    }
  });
});
