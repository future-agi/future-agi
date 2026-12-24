import { expect, it, vi } from "vitest";

// Set DNT before the real SDK loads. As in the SDK payload tests, disable
// transports and present a non-bot browser so neither explains zero events.
vi.hoisted(() => {
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
  vi.stubGlobal("XMLHttpRequest", undefined);
  Object.defineProperties(navigator, {
    sendBeacon: { configurable: true, value: vi.fn(() => true) },
    doNotTrack: { configurable: true, value: "1" },
    webdriver: { configurable: true, value: false },
    userAgent: {
      configurable: true,
      value: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    },
  });
});
vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "production",
  POSTHOG_KEY: "phc_synthetic_test_project",
  POSTHOG_HOST: "https://collector.example.test",
}));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn() },
}));

import { initPostHog, posthog } from "../posthog";
import { trackEvent } from "../../Mixpanel/mixpanel";

it("captures production auth outcomes only with browser DNT off", () => {
  initPostHog();
  const captured = vi.fn();
  posthog.on("eventCaptured", captured);
  const trackOutcomes = () => {
    trackEvent("login_failed", { reason_code: "recaptcha_not_ready", status_code: 0 });
    trackEvent("signup_submitted", { method: "email" });
    trackEvent("signup_failed", { reason_code: "validation_failed", status_code: 400 });
  };

  expect(posthog.has_opted_out_capturing()).toBe(true);
  trackOutcomes();
  expect(captured).not.toHaveBeenCalled();

  Object.defineProperty(navigator, "doNotTrack", { configurable: true, value: "0" });
  expect(posthog.has_opted_out_capturing()).toBe(false);
  trackOutcomes();
  expect(captured.mock.calls.map(([{ event }]) => event)).toEqual([
    "login_failed", "signup_submitted", "signup_failed",
  ]);
});
