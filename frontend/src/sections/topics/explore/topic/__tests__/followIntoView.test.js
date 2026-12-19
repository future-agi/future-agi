import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  FOLLOW_MAX_MS,
  POLL_MS,
  SETTLE_MS,
  followIntoView,
} from "../followIntoView";

// "Did your evals notice?" opened from Explore: the card is scrolled into
// view and kept there while the sections above it still load, then its
// outline starts.

let observers = [];
class FakeObserver {
  constructor(callback) {
    this.callback = callback;
    this.disconnect = vi.fn();
    observers.push(this);
  }
  observe() {}
  grow() {
    this.callback([]);
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  observers = [];
  vi.stubGlobal("ResizeObserver", FakeObserver);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

const card = () => ({ scrollIntoView: vi.fn() });

describe("followIntoView", () => {
  it("brings the card back each time the page above grows, then settles", () => {
    const target = card();
    const settled = vi.fn();
    followIntoView(target, settled);
    expect(target.scrollIntoView).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(SETTLE_MS - 100);
    observers[0].grow();
    expect(target.scrollIntoView).toHaveBeenCalledTimes(2);
    vi.advanceTimersByTime(SETTLE_MS - 100);
    // Still loading: not settled yet.
    expect(settled).not.toHaveBeenCalled();
    vi.advanceTimersByTime(200);
    expect(settled).toHaveBeenCalledTimes(1);
    expect(observers[0].disconnect).toHaveBeenCalled();
    observers[0].grow();
    expect(target.scrollIntoView).toHaveBeenCalledTimes(2);
  });

  it("brings the card back when a section above pushes it, though the page keeps its size", () => {
    // The app scrolls in its own frame: no resize, only the card moves.
    let top = 0;
    const target = {
      scrollIntoView: vi.fn(() => {
        top = 0;
      }),
      getBoundingClientRect: () => ({ top }),
    };
    const settled = vi.fn();
    followIntoView(target, settled);
    expect(target.scrollIntoView).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(SETTLE_MS - 200);
    // The map above loads and pushes the card 600px down.
    top = 600;
    vi.advanceTimersByTime(POLL_MS);
    expect(target.scrollIntoView).toHaveBeenCalledTimes(2);
    expect(top).toBe(0);
    // Moved, so it waits a whole settle again before the outline starts.
    vi.advanceTimersByTime(SETTLE_MS - POLL_MS);
    expect(settled).not.toHaveBeenCalled();
    vi.advanceTimersByTime(POLL_MS * 2);
    expect(settled).toHaveBeenCalledTimes(1);
  });

  it("brings a card left out of sight back before its outline starts", () => {
    // The smooth scroll never lands (the card stays below the fold, and
    // never moves, so no check sees a section push it).
    let top = 1000;
    const target = {
      scrollIntoView: vi.fn(({ behavior }) => {
        if (behavior === "auto") top = 0;
      }),
      getBoundingClientRect: () => ({ top }),
    };
    const settled = vi.fn(() => expect(top).toBe(0));
    followIntoView(target, settled);
    vi.advanceTimersByTime(SETTLE_MS + POLL_MS);
    expect(target.scrollIntoView).toHaveBeenLastCalledWith({
      behavior: "auto",
      block: "start",
    });
    expect(settled).toHaveBeenCalledTimes(1);
  });

  it("keeps following a page that still loads after ten seconds", () => {
    expect(FOLLOW_MAX_MS).toBeGreaterThanOrEqual(12000);
  });

  it("lets a person who scrolls take over", () => {
    const target = card();
    const settled = vi.fn();
    followIntoView(target, settled);
    window.dispatchEvent(new Event("wheel"));
    expect(settled).toHaveBeenCalledTimes(1);
    observers[0].grow();
    expect(target.scrollIntoView).toHaveBeenCalledTimes(1);
  });

  it("lets a person who drags the scrollbar take over", () => {
    const settled = vi.fn();
    followIntoView(card(), settled);
    window.dispatchEvent(new Event("pointerdown"));
    expect(settled).toHaveBeenCalledTimes(1);
  });

  it("stops following a page that never stops growing", () => {
    const target = card();
    const settled = vi.fn();
    followIntoView(target, settled);
    for (let t = 0; t < FOLLOW_MAX_MS; t += SETTLE_MS / 2) {
      observers[0].grow();
      vi.advanceTimersByTime(SETTLE_MS / 2);
    }
    expect(settled).toHaveBeenCalledTimes(1);
  });

  it("never settles once cleaned up", () => {
    const settled = vi.fn();
    const stop = followIntoView(card(), settled);
    stop();
    vi.advanceTimersByTime(FOLLOW_MAX_MS);
    expect(settled).not.toHaveBeenCalled();
  });
});
