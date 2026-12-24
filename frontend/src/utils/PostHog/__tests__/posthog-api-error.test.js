import { gunzipSync } from "node:zlib";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";

// The real posthog-js SDK. It keeps the fetch, XMLHttpRequest, sendBeacon and
// user agent it finds when it loads, so these are replaced first: nothing
// leaves the test, and the browser user agent is not filtered as a bot.
const { mark, campaign, requests } = vi.hoisted(() => {
  const requests = [];
  vi.stubGlobal("fetch", (url, options) => {
    requests.push({ url, body: options?.body });
    return new Promise(() => {});
  });
  vi.stubGlobal("XMLHttpRequest", undefined);
  Object.defineProperty(navigator, "sendBeacon", {
    configurable: true,
    value: (url, body) => {
      requests.push({ url, body });
      return true;
    },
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
  return { mark, campaign, requests };
});

vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "local",
  POSTHOG_KEY: "phc_synthetic_test_project",
  POSTHOG_HOST: "https://collector.example.test",
}));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), error: vi.fn(), warn: vi.fn() },
}));

import { Events } from "src/utils/Mixpanel/EventNames";
import { trackEvent } from "src/utils/Mixpanel/mixpanel";
import { setApiErrorPageRoutes } from "src/utils/apiErrorTemplates";
import {
  filterApiErrorPayload,
  identifyPostHogUser,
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

// eventCaptured runs after before_send, but before request serialization.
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

  it("leaves campaign, address and person fields on other events intact while redacting shared tokens", () => {
    const control = posthog.capture(
      "synthetic_control_event",
      { count: 1 },
      {
        $set: { plan: "free" },
        $set_once: { $initial_current_url: window.location.href },
      },
    );
    expect(filterApiErrorPayload(control)).toBe(control);
    const expectedUrl = window.location.href.replace(
      `/shared/${mark}`,
      "/shared/[shared-link]",
    );
    expect(lastSent("synthetic_control_event")).toMatchObject({
      properties: {
        ...campaign,
        count: 1,
        $current_url: expectedUrl,
        $pathname: "/shared/[shared-link]",
        $host: window.location.host,
      },
      $set: { plan: "free" },
      $set_once: { $initial_current_url: expectedUrl },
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

describe("pre-auth outcomes in the PostHog SDK payload", () => {
  const linkage = {
    distinct_id: mark,
    $anon_distinct_id: mark,
    $device_id: mark,
    $user_id: mark,
    $session_id: mark,
    $window_id: mark,
    $groups: { organization: mark },
    $set: { email: mark },
    $set_once: { username: mark },
    $process_person_profile: true,
  };
  const pageProperties = {
    distinct_id: expect.stringMatching(/^preauth-/),
    $process_person_profile: false,
    page: "/shared/{id}",
  };
  const expectedEvent = (event, fields) => ({
    event,
    uuid: expect.any(String),
    timestamp: expect.any(String),
    properties: { ...fields, ...pageProperties, token: "phc_synthetic_test_project" },
  });

  it("isolates each outcome from identified events and typed signup values on the wire", () => {
    const start = requests.length;
    const control = posthog.capture("synthetic_anonymous_control").properties;
    const anonymousId = control.distinct_id;
    const typedEmail = "typed-signup@example.test";
    const outcomes = {
      login_failed: { reason_code: "invalid_credentials", status_code: 401 },
      signup_submitted: { method: "email" },
      signup_failed: { reason_code: "validation_failed", status_code: 400 },
    };
    const capture = vi.spyOn(posthog, "capture");
    trackPostHogEvent("login_failed", { ...linkage, ...outcomes.login_failed, email: typedEmail });
    expect(capture).toHaveBeenCalledWith("login_failed", {
      ...outcomes.login_failed, ...pageProperties,
    }, { send_instantly: true });
    const pageId = capture.mock.lastCall[1].distinct_id;
    expect(posthog.get_distinct_id()).toBe(anonymousId);

    const userId = "e492357d-971d-4ac8-aa70-a749d18a995c";
    identifyPostHogUser({ id: userId });
    posthog.capture("synthetic_identified_control");
    trackEvent("signup_submitted", outcomes.signup_submitted);
    trackEvent(Events.newUserSignUp, { method: "email", email: typedEmail });
    trackEvent("signup_failed", outcomes.signup_failed);
    // Flush the batch via the SDK's browser unload handler. Keep one array per
    // request, whether the SDK sent a single event or a batch.
    window.dispatchEvent(new Event("onpagehide" in window ? "pagehide" : "unload"));
    const bodies = requests.slice(start)
      .filter(({ url }) => new URL(url).pathname === "/e/")
      .map(({ body }) => {
        const data = JSON.parse(gunzipSync(new Uint8Array(body)).toString("utf8"));
        return Array.isArray(data) ? data : [data];
      });
    const outcomeBodies = bodies.filter((body) =>
      body.some(({ event }) => Object.hasOwn(outcomes, event)),
    );
    expect(outcomeBodies).toStrictEqual(
      Object.entries(outcomes).map(([name, fields]) => [expectedEvent(name, fields)]),
    );
    const excluded = [
      anonymousId, control.$device_id, control.$session_id, control.$window_id,
      userId, typedEmail, mark,
    ];
    for (const [event] of outcomeBodies) {
      expect(event.properties.distinct_id).toBe(pageId);
      const serialized = JSON.stringify(event);
      for (const value of excluded) {
        expect(value).toEqual(expect.any(String));
        expect(serialized).not.toContain(value);
      }
    }

    const withProperties = (event, properties) => expect.objectContaining({
      event, properties: expect.objectContaining(properties),
    });
    expect(bodies).toContainEqual(expect.arrayContaining([
      withProperties("$identify", { distinct_id: userId, $anon_distinct_id: anonymousId }),
    ]));
    expect(bodies).toContainEqual(expect.arrayContaining([
      withProperties("synthetic_identified_control", { distinct_id: userId }),
      withProperties(Events.newUserSignUp, { email: typedEmail }),
    ]));
    expect(JSON.stringify(bodies.filter((body) => !outcomeBodies.includes(body)))).not.toContain(pageId);
  });

  it("keeps caller $set.email out of feature flags when capturing through the helper", () => {
    const setFlagProperties = vi.spyOn(posthog, "setPersonPropertiesForFlags");
    const start = sent.length;
    const fields = { reason_code: "invalid_credentials", status_code: 401 };
    trackPostHogEvent("login_failed", { ...fields, $set: { email: "flags-only-sentinel@example.test" } });

    expect(sent.slice(start)).toStrictEqual([expectedEvent("login_failed", fields)]);
    expect(setFlagProperties).not.toHaveBeenCalled();
  });

  it.each(["login_failed", "signup_failed"])("filters the raw %s envelope after SDK enrichment", (name) => {
    posthog.capture(name, {
      ...linkage,
      reason_code: mark,
      status_code: "403",
      result: { error_code: mark, message: mark },
      response: { data: { message: mark } },
      email: mark,
      username: mark,
      page: window.location.href,
    }, { $set: linkage.$set, $set_once: linkage.$set_once });
    expect(lastSent(name)).toStrictEqual(expectedEvent(name, { reason_code: "unknown", status_code: 0 }));
  });

  it.each(["email", "aws_marketplace", "gcp_marketplace"])("sends the %s submission without the form", (method) => {
    trackEvent("signup_submitted", { ...linkage, method, email: mark, onboarding_token: mark });
    expect(lastSent("signup_submitted")).toStrictEqual(expectedEvent("signup_submitted", { method }));
  });

  it("drops a submission with an undeclared method at either entry point", () => {
    const count = sent.length;
    expect(trackEvent("signup_submitted", { method: mark })).toBe(false);
    posthog.capture("signup_submitted", { method: mark });
    expect(sent).toHaveLength(count);
  });
});
