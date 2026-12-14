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
});
