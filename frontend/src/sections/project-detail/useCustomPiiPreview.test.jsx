import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  CUSTOM_PII_PREVIEW_TIMEOUT_MS,
  useCustomPiiPreview,
} from "./useCustomPiiPreview";

const payload = JSON.stringify([
  "aaaa",
  [{ name: "r", regex: "a", replacement: "<X>" }],
]);

describe("useCustomPiiPreview runs the preview in a worker", () => {
  let workers;

  beforeEach(() => {
    vi.useFakeTimers();
    workers = [];
    vi.stubGlobal(
      "Worker",
      class {
        constructor() {
          this.terminated = false;
          this.posted = null;
          workers.push(this);
        }
        postMessage(message) {
          this.posted = message;
        }
        terminate() {
          this.terminated = true;
        }
      },
    );
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("shows the worker's answer and terminates the worker", () => {
    const { result } = renderHook(() => useCustomPiiPreview(payload));
    expect(workers).toHaveLength(1);
    expect(workers[0].posted.sample).toBe("aaaa");
    act(() => workers[0].onmessage({ data: { text: "<X><X>", invalid: [] } }));
    expect(result.current.text).toBe("<X><X>");
    expect(workers[0].terminated).toBe(true);
  });

  it("terminates a worker that does not answer in time", () => {
    const { result } = renderHook(() => useCustomPiiPreview(payload));
    act(() => vi.advanceTimersByTime(CUSTOM_PII_PREVIEW_TIMEOUT_MS + 1));
    expect(workers[0].terminated).toBe(true);
    expect(result.current.text).toBe("aaaa");
    expect(result.current.invalid[0]).toMatch(/too long/);
  });

  it("terminates the worker when the component unmounts", () => {
    const { unmount } = renderHook(() => useCustomPiiPreview(payload));
    unmount();
    expect(workers[0].terminated).toBe(true);
  });
});
