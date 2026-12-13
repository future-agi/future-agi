import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  trackEvent: vi.fn(),
  warn: vi.fn(),
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: { recaptchaTokenFailed: "Recaptcha_token_failed" },
  trackEvent: mocks.trackEvent,
}));
vi.mock("src/utils/logger", () => ({ default: { warn: mocks.warn } }));

// A fresh module per test: the service keeps its executor and its
// once-per-page warning in module state.
const loadService = async (siteKey) => {
  vi.resetModules();
  vi.doMock("src/config-global", () => ({ GOOGLE_SITE_KEY: siteKey }));
  return import("src/utils/recaptchaService");
};

const reported = () =>
  mocks.trackEvent.mock.calls.map(([event, properties]) => [event, properties]);

describe("getRecaptchaToken", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.doUnmock("src/config-global");
    document
      .querySelectorAll('script[src*="recaptcha/api.js"]')
      .forEach((el) => el.remove());
    delete window.grecaptcha;
  });

  it("sends no token without a site key and reports that once", async () => {
    const service = await loadService("");

    await expect(service.getRecaptchaToken("login")).resolves.toBe("");
    await expect(service.getRecaptchaToken("signup")).resolves.toBe("");

    await vi.waitFor(() =>
      expect(reported()).toEqual([
        [
          "Recaptcha_token_failed",
          { reason: "recaptcha_site_key_missing", action: "login" },
        ],
      ]),
    );
  });

  it("returns the token the executor gives", async () => {
    const service = await loadService("synthetic-site-key");
    const executor = vi.fn(async () => "synthetic-token");
    service.setRecaptchaExecutor(executor);

    await expect(service.getRecaptchaToken("login", 50, 50)).resolves.toBe(
      "synthetic-token",
    );
    expect(executor).toHaveBeenCalledWith("login");
    expect(mocks.trackEvent).not.toHaveBeenCalled();
  });

  it("waits for a late executor", async () => {
    const service = await loadService("synthetic-site-key");
    const pending = service.getRecaptchaToken("signup", 1000, 50);
    service.setRecaptchaExecutor(async () => "late-token");

    await expect(pending).resolves.toBe("late-token");
  });

  it("rejects with load_failed when the script never becomes ready", async () => {
    const service = await loadService("synthetic-site-key");

    const error = await service
      .getRecaptchaToken("signup", 10, 50)
      .catch((caught) => caught);

    expect(error).toBeInstanceOf(service.RecaptchaNotReadyError);
    expect(error.reason).toBe("recaptcha_load_failed");
    expect(service.isRecaptchaError(error)).toBe(true);
    await vi.waitFor(() =>
      expect(reported()).toEqual([
        [
          "Recaptcha_token_failed",
          { reason: "recaptcha_load_failed", action: "signup" },
        ],
      ]),
    );
  });

  it("bounds an execute that never settles and does not retry it", async () => {
    const service = await loadService("synthetic-site-key");
    const executor = vi.fn(() => new Promise(() => {}));
    service.setRecaptchaExecutor(executor);

    const error = await service
      .getRecaptchaToken("login", 50, 10)
      .catch((caught) => caught);

    expect(error.reason).toBe("recaptcha_timeout");
    expect(executor).toHaveBeenCalledTimes(1);
    await vi.waitFor(() =>
      expect(reported()).toEqual([
        [
          "Recaptcha_token_failed",
          { reason: "recaptcha_timeout", action: "login" },
        ],
      ]),
    );
  });

  it("retries a failed execute once", async () => {
    const service = await loadService("synthetic-site-key");
    const executor = vi
      .fn()
      .mockRejectedValueOnce(new Error("synthetic execute failure"))
      .mockResolvedValueOnce("second-token");
    service.setRecaptchaExecutor(executor);

    await expect(service.getRecaptchaToken("login", 50, 50)).resolves.toBe(
      "second-token",
    );
    expect(executor).toHaveBeenCalledTimes(2);
    expect(mocks.trackEvent).not.toHaveBeenCalled();
  });

  it("never returns an empty token when a site key is set", async () => {
    const service = await loadService("synthetic-site-key");
    const executor = vi.fn(async () => "");
    service.setRecaptchaExecutor(executor);

    const error = await service
      .getRecaptchaToken("refresh", 50, 50)
      .catch((caught) => caught);

    expect(error.reason).toBe("recaptcha_execute_failed");
    expect(executor).toHaveBeenCalledTimes(2);
    await vi.waitFor(() =>
      expect(reported()).toEqual([
        [
          "Recaptcha_token_failed",
          { reason: "recaptcha_execute_failed", action: "refresh" },
        ],
      ]),
    );
  });

  it("falls back to recaptcha.net when google.com script errors", async () => {
    const service = await loadService("synthetic-site-key");
    const pending = service.getRecaptchaToken("signup", 500, 50);

    const primary = document.querySelector(
      'script[src*="www.google.com/recaptcha/api.js"]',
    );
    expect(primary).not.toBeNull();
    primary.onerror(new Event("error"));

    let fallback;
    await vi.waitFor(() => {
      fallback = document.querySelector(
        'script[src*="www.recaptcha.net/recaptcha/api.js"]',
      );
      expect(fallback).not.toBeNull();
    });

    window.grecaptcha = {
      ready: (cb) => cb(),
      execute: vi.fn(async () => "fallback-host-token"),
    };
    fallback.onload(new Event("load"));

    await expect(pending).resolves.toBe("fallback-host-token");
    expect(window.grecaptcha.execute).toHaveBeenCalledWith(
      "synthetic-site-key",
      { action: "signup" },
    );
    expect(mocks.trackEvent).not.toHaveBeenCalled();
  });

  it("replaces a stalled script with recaptcha.net on retry after timeout", async () => {
    const service = await loadService("synthetic-site-key");

    // Simulate a script tag already injected by GoogleReCaptchaProvider that stalls.
    const stalled = document.createElement("script");
    stalled.id = "google-recaptcha-v3";
    stalled.src =
      "https://www.google.com/recaptcha/api.js?render=synthetic-site-key";
    document.head.appendChild(stalled);

    await expect(service.getRecaptchaToken("signup", 10, 50)).rejects.toThrow(
      "recaptcha-not-ready",
    );

    // User clicks "Try again": service must replace stalled script with recaptcha.net.
    const retry = service.getRecaptchaToken("signup", 500, 50);

    let fallback;
    await vi.waitFor(() => {
      fallback = document.querySelector(
        'script[src*="www.recaptcha.net/recaptcha/api.js"]',
      );
      expect(fallback).not.toBeNull();
    });

    window.grecaptcha = {
      ready: (cb) => cb(),
      execute: vi.fn(async () => "recovered-token"),
    };
    fallback.onload(new Event("load"));

    await expect(retry).resolves.toBe("recovered-token");
  });

  it("fails fast when both reCAPTCHA hosts actively error", async () => {
    const service = await loadService("synthetic-site-key");
    const pending = service.getRecaptchaToken("signup", 5000, 50);

    const primary = document.querySelector(
      'script[src*="www.google.com/recaptcha/api.js"]',
    );
    expect(primary).not.toBeNull();
    primary.onerror(new Event("error"));

    let fallback;
    await vi.waitFor(() => {
      fallback = document.querySelector(
        'script[src*="www.recaptcha.net/recaptcha/api.js"]',
      );
      expect(fallback).not.toBeNull();
    });
    fallback.onerror(new Event("error"));

    const error = await pending.catch((caught) => caught);
    expect(error).toBeInstanceOf(service.RecaptchaNotReadyError);
    expect(error.reason).toBe("recaptcha_load_failed");
  });

  it("keeps the retry script when a script from a timed-out attempt errors late", async () => {
    const service = await loadService("synthetic-site-key");

    // First attempt injects google.com, which stalls until the wait times out.
    await expect(service.getRecaptchaToken("signup", 10, 50)).rejects.toThrow(
      "recaptcha-not-ready",
    );
    const stalePrimary = document.querySelector(
      'script[src*="www.google.com/recaptcha/api.js"]',
    );
    expect(stalePrimary).not.toBeNull();

    // Retry starts with recaptcha.net.
    const retry = service.getRecaptchaToken("signup", 500, 50);
    let fallback;
    await vi.waitFor(() => {
      fallback = document.querySelector(
        'script[src*="www.recaptcha.net/recaptcha/api.js"]',
      );
      expect(fallback).not.toBeNull();
    });

    // The abandoned google.com attempt reports its error only now.
    stalePrimary.onerror(new Event("error"));
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(fallback.isConnected).toBe(true);
    expect(
      document.querySelectorAll('script[src*="recaptcha/api.js"]'),
    ).toHaveLength(1);

    window.grecaptcha = {
      ready: (cb) => cb(),
      execute: vi.fn(async () => "retry-token"),
    };
    fallback.onload(new Event("load"));

    await expect(retry).resolves.toBe("retry-token");
  });

  it("does not inject any script on preload when site key is empty", async () => {
    const service = await loadService("");
    service.preloadRecaptcha();
    expect(
      document.querySelector('script[src*="recaptcha/api.js"]'),
    ).toBeNull();
  });
});
