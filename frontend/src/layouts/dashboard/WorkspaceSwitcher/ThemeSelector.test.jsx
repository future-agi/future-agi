import React from "react";
import { createEvent, fireEvent, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";

import ThemeSelector from "./ThemeSelector";

function renderOpen({ pinned = false } = {}) {
  const setOpen = vi.fn();
  const timer = { current: null };
  const anchor = document.createElement("div");
  document.body.appendChild(anchor);
  render(
    <ThemeSelector
      open
      anchorEl={anchor}
      setOpen={setOpen}
      pinned={pinned}
      ref={timer}
    />,
  );
  const panel = screen.getByText("Light").closest('[role="group"] > div');
  return { setOpen, timer, panel };
}

describe("ThemeSelector", () => {
  afterEach(() => vi.useRealTimers());

  it("stays open when the row's close timer starts after the pointer is already on the panel", () => {
    vi.useFakeTimers();
    const { setOpen, timer, panel } = renderOpen();
    // Browsers fire the row's mouseleave after the panel's pointerenter.
    timer.current = setTimeout(() => setOpen(false), 100);
    fireEvent.mouseEnter(panel);
    vi.advanceTimersByTime(200);
    expect(setOpen).not.toHaveBeenCalledWith(false);
  });

  it("stays open when the pointer leaves it after a click opened it", () => {
    vi.useFakeTimers();
    const { setOpen, panel } = renderOpen({ pinned: true });
    // jsdom drops pointerType, so set it on a real pointerout (React's leave).
    const leave = createEvent.pointerOut(panel);
    Object.defineProperty(leave, "pointerType", { value: "mouse" });
    fireEvent(panel, leave);
    vi.advanceTimersByTime(200);
    expect(setOpen).not.toHaveBeenCalledWith(false);
  });
});
