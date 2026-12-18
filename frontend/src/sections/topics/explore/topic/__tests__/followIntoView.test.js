import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FOLLOW_MAX_MS, SETTLE_MS, followIntoView } from "../followIntoView";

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

  it("lets a person who scrolls take over", () => {
    const target = card();
    const settled = vi.fn();
    followIntoView(target, settled);
    window.dispatchEvent(new Event("wheel"));
    expect(settled).toHaveBeenCalledTimes(1);
    observers[0].grow();
    expect(target.scrollIntoView).toHaveBeenCalledTimes(1);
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
