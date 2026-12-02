import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const trackEvent = vi.fn();
vi.mock("src/utils/Mixpanel", () => ({
  Events: { authPageTiming: "auth_page_timing" },
  trackEvent: (...args) => trackEvent(...args),
}));

// The module remembers the path the document landed on, so each test sets the
// address first and loads a fresh copy.
const load = async (path) => {
  window.history.pushState({}, "", path);
  vi.resetModules();
  return import("../authPageTiming");
};

const EXPECTED_KEYS = [
  "auth_chunk_loaded_ms",
  "deployment_info_ms",
  "fcp_ms",
  "form_factor",
  "lcp_ms",
  "route",
  "ttfb_ms",
];

describe("auth_page_timing", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    trackEvent.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    window.history.pushState({}, "", "/");
  });

  it("fires once with the expected keys after LCP settles", async () => {
    let notify;
    class FakeObserver {
      constructor(callback) {
        notify = callback;
      }
      observe() {}
      disconnect() {}
    }
    vi.stubGlobal("PerformanceObserver", FakeObserver);
    const { markAuthTiming, reportAuthPageTiming } = await load(
      "/auth/jwt/login",
    );
    markAuthTiming("auth_chunk_loaded_ms");
    markAuthTiming("deployment_info_ms");

    reportAuthPageTiming("login");
    reportAuthPageTiming("login");
    notify({ getEntries: () => [{ startTime: 1200.4 }, { startTime: 3100.6 }] });
    expect(trackEvent).not.toHaveBeenCalled();

    vi.advanceTimersByTime(3000);
    expect(trackEvent).toHaveBeenCalledTimes(1);
    const [name, props] = trackEvent.mock.calls[0];
    expect(name).toBe("auth_page_timing");
    expect(Object.keys(props).sort()).toEqual(EXPECTED_KEYS);
    expect(props.route).toBe("login");
    expect(props.lcp_ms).toBe(3101);
    expect(["mobile", "desktop", "unknown"]).toContain(props.form_factor);

    vi.advanceTimersByTime(60000);
    window.dispatchEvent(new Event("keydown"));
    expect(trackEvent).toHaveBeenCalledTimes(1);
  });

  it("sends early on first input", async () => {
    const { reportAuthPageTiming } = await load("/auth/jwt/register");
    reportAuthPageTiming("register");
    window.dispatchEvent(new Event("pointerdown"));
    expect(trackEvent).toHaveBeenCalledTimes(1);
    expect(trackEvent.mock.calls[0][1].route).toBe("register");
  });

  it("sends when the tab is hidden", async () => {
    const { reportAuthPageTiming } = await load("/auth/jwt/login");
    reportAuthPageTiming("login");
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    document.dispatchEvent(new Event("visibilitychange"));
    expect(trackEvent).toHaveBeenCalledTimes(1);
  });

  it("never throws and reports LCP as null without PerformanceObserver", async () => {
    vi.stubGlobal("PerformanceObserver", undefined);
    const { reportAuthPageTiming } = await load("/auth/jwt/login");
    expect(() => reportAuthPageTiming("login")).not.toThrow();
    vi.advanceTimersByTime(3000);
    expect(trackEvent).toHaveBeenCalledTimes(1);
    const props = trackEvent.mock.calls[0][1];
    expect(props.lcp_ms).toBeNull();
    expect(Object.keys(props).sort()).toEqual(EXPECTED_KEYS);
  });

  it("never throws when the observer or the tracker fails", async () => {
    vi.stubGlobal(
      "PerformanceObserver",
      class {
        constructor() {
          throw new Error("unsupported");
        }
      },
    );
    trackEvent.mockImplementation(() => {
      throw new Error("tracker down");
    });
    const { reportAuthPageTiming } = await load("/auth/jwt/login");
    expect(() => reportAuthPageTiming("login")).not.toThrow();
    expect(() => vi.advanceTimersByTime(3000)).not.toThrow();
  });

  it("ignores documents that did not land on the page", async () => {
    const { markAuthTiming, reportAuthPageTiming } = await load("/dashboard");
    markAuthTiming("deployment_info_ms");
    reportAuthPageTiming("login");
    vi.advanceTimersByTime(60000);
    expect(trackEvent).not.toHaveBeenCalled();
  });

  it("ignores a view that is not the landing page", async () => {
    const { reportAuthPageTiming } = await load("/auth/jwt/login");
    reportAuthPageTiming("register");
    vi.advanceTimersByTime(60000);
    expect(trackEvent).not.toHaveBeenCalled();
  });
});
