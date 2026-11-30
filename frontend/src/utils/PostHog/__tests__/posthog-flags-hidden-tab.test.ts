// A tab opened in the background: the library holds its first page view
// until the tab is shown, but loads feature flags at once. The flag request
// carries the first page address stored by an earlier visit (here in the
// cookie shared across the site's subdomains), so it is projected before any
// event is captured.
import { describe, expect, it, vi } from "vitest";
import {
  ORIGIN,
  REFERRER,
  REFERRER_ORIGIN,
  WIRE_ROUTES,
  decodeRequests,
  eventsIn,
  expectNoMarkers,
  isFlagsRequest,
  loadRemoteConfig,
  persistenceKey,
  recordEventsBeforeHook,
  wait,
  type SentRequest,
} from "./posthogWire";

const transport = vi.hoisted(() => {
  vi.stubEnv("VITE_POSTHOG_KEY", "phc_synthetic_project_key");
  vi.stubEnv("VITE_POSTHOG_HOST", "https://posthog.example.test");
  vi.stubEnv("VITE_ENVIRONMENT", "production");

  const requests: SentRequest[] = [];
  // Stands in for the browser's fetch (the library keeps a reference to it
  // when it loads): records each request and answers it with success.
  globalThis.fetch = (async (input: unknown, init?: { body?: unknown }) => {
    requests.push({ url: String(input), body: init?.body });
    return { status: 200, text: async () => "{}" };
  }) as unknown as typeof fetch;
  // The library prefers fetch; requests sent another way are recorded too.
  class RecordingXMLHttpRequest {
    url = "";
    readyState = 0;
    status = 0;
    responseText = "";
    withCredentials = false;
    onreadystatechange: (() => void) | null = null;
    open(_method: string, url: string) {
      this.url = url;
    }
    setRequestHeader() {}
    send(body: unknown) {
      requests.push({ url: this.url, body });
      this.readyState = 4;
      this.status = 200;
      this.responseText = "{}";
      setTimeout(() => this.onreadystatechange?.(), 0);
    }
    abort() {}
  }
  window.XMLHttpRequest =
    RecordingXMLHttpRequest as unknown as typeof XMLHttpRequest;
  return { requests };
});

import { initPostHog, posthog } from "../posthog";

// The first page this browser opened, stored by the library before this
// page load: a user's page, with the screen's filter in the query string.
const FIRST_PAGE =
  `${ORIGIN}/dashboard/users/${encodeURIComponent("cust.USERMAILQ7@example.test")}` +
  `?primaryTraceFilter=${encodeURIComponent('[{"column_id":"CUSTNAME7Q"}]')}` +
  "#frag-HASHMARK5";
const STORED_PERSON_INFO = {
  $initial_person_info: { r: REFERRER, u: FIRST_PAGE },
};

describe("PostHog feature flag request before any event", () => {
  it("sends the stored first page as origin + route template while the tab is hidden", async () => {
    window.history.replaceState(
      null,
      "",
      "/dashboard/observe/synthetic-project-PROJM3/llm-tracing?tab=USERTABQ2",
    );
    document.cookie = `${persistenceKey}=${encodeURIComponent(
      JSON.stringify(STORED_PERSON_INFO),
    )}; path=/`;
    Object.defineProperty(document, "visibilityState", {
      configurable: true,
      get: () => "hidden",
    });

    // As main.jsx starts it: with the startup tree, before the Router has
    // registered its routes.
    initPostHog({ routes: WIRE_ROUTES });
    const beforeHook = recordEventsBeforeHook(posthog);
    loadRemoteConfig();
    await wait(100);

    const decoded = decodeRequests(transport.requests);
    const first = decoded.findIndex(isFlagsRequest);
    expect(first).toBeGreaterThanOrEqual(0);
    // No event was captured, so the before_send hook never ran.
    expect(beforeHook).toEqual([]);
    expect(eventsIn(decoded)).toEqual([]);
    expect(document.visibilityState).toBe("hidden");
    expectNoMarkers([decoded[first]]);
    const { person_properties: person } = decoded[first].json as {
      person_properties: Record<string, unknown>;
    };
    expect(person).toMatchObject({
      $initial_current_url: `${ORIGIN}/dashboard/users/:id`,
      $initial_pathname: "/dashboard/users/:id",
      $initial_referrer: REFERRER_ORIGIN,
    });
  });
});
