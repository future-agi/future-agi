import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";

// The real posthog-js SDK. It keeps the fetch, XMLHttpRequest, sendBeacon and
// user agent it finds when it loads, so these are replaced first: nothing
// leaves the test, and the browser user agent is not filtered as a bot.
const { mark, campaign } = vi.hoisted(() => {
  const never = () => new Promise(() => {});
  vi.stubGlobal("fetch", vi.fn(never));
  vi.stubGlobal("XMLHttpRequest", undefined);
  Object.defineProperty(navigator, "sendBeacon", {
    configurable: true,
    value: vi.fn(() => true),
  });
  Object.defineProperty(navigator, "webdriver", {
    configurable: true,
    value: false,
  });
  Object.defineProperty(navigator, "userAgent", {
    configurable: true,
    value:
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 " +
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
  });
  const mark = "SYNTHETIC-SHARE-TOKEN-4f1c9e";
  const campaign = {
    utm_source: "fixture-source",
    utm_campaign: "fixture-campaign",
    gclid: "fixture-google-click",
    fbclid: "fixture-facebook-click",
    msclkid: "fixture-microsoft-click",
  };
  const query = new URLSearchParams({ ref: mark, ...campaign });
  window.history.replaceState({}, "", `/shared/${mark}?${query}#${mark}`);
  return { mark, campaign };
});

vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "local",
  POSTHOG_KEY: "phc_synthetic_test_project",
  POSTHOG_HOST: "https://collector.example.test",
}));
vi.mock("src/utils/sessionReplayPolicy", () => ({
  SESSION_REPLAY_URL_BLOCKLIST: [],
}));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn(), warn: vi.fn() },
}));

import { trackEvent } from "src/utils/Mixpanel/mixpanel";
import { setApiErrorPageRoutes } from "src/utils/apiErrorTemplates";
import {
  filterApiErrorPayload,
  initPostHog,
  posthog,
  trackPostHogEvent,
} from "../posthog";

const API_ERROR = {
  route: "/tracer/shared/{id}/",
  method: "get",
  status_code: 503,
  transport_code: "none",
  error_code: "SERVICE_UNAVAILABLE",
  duration_ms: 42,
  page: "/shared/{id}",
  sample_rate: 1,
  dropped_count: 12,
};

// Events as the SDK hands them to the transport, after before_send.
const sent = [];
const lastSent = (name) => sent.filter(({ event }) => event === name).at(-1);

let withdrawRoutes;
let anonymousError;
beforeAll(() => {
  withdrawRoutes = setApiErrorPageRoutes([{ path: "/shared/:token" }]);
  initPostHog();
  posthog.on("eventCaptured", (event) =>
    sent.push(JSON.parse(JSON.stringify(event))),
  );
  trackPostHogEvent("api_error", { ...API_ERROR });
  anonymousError = lastSent("api_error");
  posthog.group("organization", "fixture-org");
});
afterEach(() => vi.restoreAllMocks());
afterAll(() => withdrawRoutes());

describe("api_error in the PostHog SDK payload", () => {
  it("preserves the SDK's false person-processing flag on an anonymous capture", () => {
    expect(anonymousError.properties.$groups ?? {}).toEqual({});
    expect(anonymousError.properties.$process_person_profile).toBe(false);
  });

  it("sends only the error schema and attribution, not URLs or campaign values", () => {
    const control = posthog.capture("synthetic_grouped_control").properties;
    trackEvent("api_error", API_ERROR);
    const event = lastSent("api_error");

    expect(event).toStrictEqual({
      event: "api_error",
      uuid: expect.any(String),
      timestamp: expect.any(String),
      properties: {
        ...API_ERROR,
        token: "phc_synthetic_test_project",
        distinct_id: posthog.get_distinct_id(),
        $groups: { organization: "fixture-org" },
        ...(Object.hasOwn(control, "$process_person_profile") && {
          $process_person_profile: control.$process_person_profile,
        }),
        $lib: "web",
        $lib_version: control.$lib_version,
        $insert_id: expect.any(String),
        $time: expect.any(Number),
        $device_id: expect.any(String),
        $session_id: expect.any(String),
        $window_id: expect.any(String),
      },
    });
    const payload = JSON.stringify(event);
    expect(payload).not.toContain("//");
    for (const value of [mark, ...Object.values(campaign)]) {
      expect(payload).not.toContain(value);
    }
  });

  it("keeps caller identity and person updates out of the SDK capture", () => {
    const previous = lastSent("api_error");
    const distinctId = posthog.get_distinct_id();
    const capture = vi.spyOn(posthog, "capture");
    const setFlagProperties = vi.spyOn(posthog, "setPersonPropertiesForFlags");
    trackPostHogEvent("api_error", {
      ...API_ERROR,
      distinct_id: "caller-id",
      token: "caller-token",
      $groups: { organization: "caller-org" },
      $device_id: "caller-device",
      $set: { plan: "caller-plan" },
      $set_once: { cohort: "caller-cohort" },
    });

    expect(capture).toHaveBeenCalledWith("api_error", API_ERROR);
    expect(setFlagProperties).not.toHaveBeenCalled();
    const event = lastSent("api_error");
    expect(event).not.toBe(previous);
    expect(event.properties).toMatchObject({
      distinct_id: distinctId,
      token: "phc_synthetic_test_project",
      $groups: { organization: "fixture-org" },
    });
  });

  it("preserves the SDK version supplied to the send hook", () => {
    const event = filterApiErrorPayload({
      event: "api_error",
      properties: { $lib_version: "0.0.0-test" },
    });
    expect(event.properties.$lib_version).toBe("0.0.0-test");
  });

  it("validates all nine application fields in the SDK send hook", () => {
    posthog.capture("api_error", {
      route: `/tracer/shared/${mark}/`,
      method: "TRACE",
      status_code: "503",
      transport_code: mark,
      error_code: "UNDECLARED_CODE_123",
      duration_ms: -1,
      page: `/shared/${mark}`,
      sample_rate: 0.5,
      dropped_count: Number.MAX_SAFE_INTEGER + 1,
    });
    const { properties } = lastSent("api_error");
    expect(properties).toMatchObject({
      route: "unmatched",
      method: "other",
      transport_code: "other",
      error_code: "other",
      page: "unmatched",
    });
    for (const key of ["status_code", "duration_ms", "sample_rate", "dropped_count"]) {
      expect(properties).not.toHaveProperty(key);
    }
    expect(JSON.stringify(properties)).not.toContain(mark);
  });

  it("leaves campaign, address and person fields on other events untouched", () => {
    const control = posthog.capture(
      "synthetic_control_event",
      { count: 1 },
      {
        $set: { plan: "free" },
        $set_once: { $initial_current_url: window.location.href },
      },
    );
    expect(filterApiErrorPayload(control)).toBe(control);
    expect(lastSent("synthetic_control_event")).toMatchObject({
      properties: {
        ...campaign,
        count: 1,
        $current_url: window.location.href,
        $pathname: `/shared/${mark}`,
        $host: window.location.host,
      },
      $set: { plan: "free" },
      $set_once: { $initial_current_url: window.location.href },
    });
  });

  // If api_error is first, the SDK has already marked initial properties as sent
  // before before_send strips $set_once. Later captures may lack that attribution.
  it("drops person updates at both levels, including non-address fields", () => {
    const updates = { $set: { plan: "free" }, $set_once: { cohort: "alpha" } };
    const event = posthog.capture("api_error", { ...API_ERROR, ...updates }, updates);
    expect(event.properties).toMatchObject(API_ERROR);
    for (const key of Object.keys(updates)) {
      expect(event).not.toHaveProperty(key);
      expect(event.properties).not.toHaveProperty(key);
    }
  });
});
