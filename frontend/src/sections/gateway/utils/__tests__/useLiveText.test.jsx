import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { formatResetCountdown } from "../resetWindow";
import { useLiveText } from "../useLiveText";

const NOW = Date.parse("2026-12-30T10:00:00Z");

describe("useLiveText", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
  });
  afterEach(() => vi.useRealTimers());

  it("counts a reset down without a render from its parent", () => {
    const resetsAt = new Date(NOW + 42000).toISOString();
    const { result } = renderHook(() =>
      useLiveText(() => formatResetCountdown(resetsAt)),
    );
    expect(result.current).toBe("Resets in 42s");
    act(() => vi.advanceTimersByTime(2000));
    expect(result.current).toBe("Resets in 40s");
    act(() => vi.advanceTimersByTime(60000));
    expect(result.current).toBe("Resetting now");
  });

  it("renders again only when the text changes", () => {
    const resetsAt = new Date(NOW + 5 * 3600 * 1000).toISOString();
    let renders = 0;
    renderHook(() => {
      renders += 1;
      return useLiveText(() => formatResetCountdown(resetsAt));
    });
    act(() => vi.advanceTimersByTime(30000));
    expect(renders).toBeLessThanOrEqual(2);
  });

  it("shares one timer and stops it with the last countdown", () => {
    const first = renderHook(() => useLiveText(() => "a"));
    const second = renderHook(() => useLiveText(() => "b"));
    renderHook(() => useLiveText(() => "c", false));
    expect(vi.getTimerCount()).toBe(1);
    first.unmount();
    expect(vi.getTimerCount()).toBe(1);
    second.unmount();
    expect(vi.getTimerCount()).toBe(0);
  });
});
