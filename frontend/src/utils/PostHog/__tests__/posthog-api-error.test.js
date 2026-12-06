import { beforeAll, describe, expect, it, vi } from "vitest";

// The real posthog-js SDK. It keeps the fetch, XMLHttpRequest, sendBeacon and
// user agent it finds when it loads, so these are replaced first: nothing
// leaves the test, and the browser user agent is not filtered as a bot.
const MARK = vi.hoisted(() => {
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
  // The page the SDK reads its address fields from.
  window.history.replaceState({}, "", `/shared/${mark}?ref=${mark}#${mark}`);
  return mark;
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
import {
  initPostHog,
  posthog,
  trackPostHogEvent,
  withoutApiErrorAddress,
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
};

const ADDRESS_KEY = /url|href|host|path|referr|domain/i;

// Events as the SDK hands them to the transport, after before_send.
const sent = [];
const lastSent = (name) => sent.filter(({ event }) => event === name).at(-1);

beforeAll(() => {
  initPostHog();
  posthog.on("eventCaptured", (event) =>
    sent.push(JSON.parse(JSON.stringify(event))),
  );
});

describe("api_error in the PostHog SDK payload", () => {
  it("sends the eight properties without the browser address", () => {
    trackEvent("api_error", API_ERROR);
    const event = lastSent("api_error");

    expect(event).toBeDefined();
    expect(JSON.stringify(event)).not.toContain(MARK);
    expect(event.properties).toMatchObject(API_ERROR);
    for (const key of [
      "$current_url",
      "$pathname",
      "$host",
      "$referrer",
      "$referring_domain",
      "$session_entry_url",
      "$session_entry_pathname",
      "$session_entry_host",
      "$session_entry_referrer",
      "$session_entry_referring_domain",
    ]) {
      expect(event.properties).not.toHaveProperty(key);
    }
    for (const [key, value] of Object.entries(event.properties)) {
      if (!key.startsWith("$")) continue;
      expect(key).not.toMatch(ADDRESS_KEY);
      if (typeof value === "string") {
        expect(value).not.toMatch(/^(?:[a-z][a-z\d+.-]*:\/\/|\/)/i);
      }
    }
    // Same identity as every other event; nothing about the person is added.
    expect(event.properties.distinct_id).toBe(posthog.get_distinct_id());
    expect(event.$set).toBeUndefined();
    expect(event.$set_once).toBeUndefined();
  });

  it("leaves other events' address fields as the SDK sets them", () => {
    trackPostHogEvent("synthetic_control_event", {});
    const event = lastSent("synthetic_control_event");

    expect(event).toBeDefined();
    expect(event.properties.$current_url).toContain(MARK);
    expect(event.properties.$pathname).toBe(`/shared/${MARK}`);
    expect(event.properties.$host).toBe(window.location.host);
  });

  it("removes address fields from an event's $set and $set_once", () => {
    // The shape of a real captured event, including person properties.
    const captured = posthog.capture(
      "synthetic_control_event",
      { count: 1 },
      {
        $set: { $current_url: window.location.href, plan: "free" },
        $set_once: {
          $initial_current_url: window.location.href,
          $initial_pathname: window.location.pathname,
          $initial_host: window.location.host,
          $initial_referrer: "https://referrer.example.test/landing",
          $initial_referring_domain: "referrer.example.test",
          $initial_utm_source: "newsletter",
        },
      },
    );
    expect(captured.$set_once.$initial_current_url).toContain(MARK);

    const cleaned = withoutApiErrorAddress({ ...captured, event: "api_error" });

    expect(JSON.stringify(cleaned)).not.toContain(MARK);
    expect(JSON.stringify(cleaned)).not.toContain("referrer.example.test");
    expect(cleaned.$set).toEqual({ plan: "free" });
    expect(cleaned.$set_once).toEqual({ $initial_utm_source: "newsletter" });
    expect(cleaned.uuid).toBe(captured.uuid);
    expect(cleaned.timestamp).toBe(captured.timestamp);
    expect(cleaned.properties.count).toBe(1);
    expect(cleaned.properties.token).toBe(captured.properties.token);
    expect(cleaned.properties.distinct_id).toBe(captured.properties.distinct_id);

    // Any other event is returned as it is.
    expect(withoutApiErrorAddress(captured)).toBe(captured);
  });
});
