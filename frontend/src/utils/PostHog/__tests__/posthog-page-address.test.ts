// Runs the real posthog-js library with the app's own PostHog set-up and
// decodes every request it sends, so the page addresses the library adds by
// itself ($current_url, $referrer, $initial_*, $session_entry_*, link hrefs,
// and the person properties sent with feature flag requests) are checked.
import { describe, expect, it, vi } from "vitest";
import { setAnalyticsRoutes } from "src/utils/analyticsRouteRegistry";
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

import {
  identifyPostHogUser,
  initPostHog,
  posthog,
  trackPostHogEvent,
} from "../posthog";

// Observe keeps the customer's filter and the selected graph evals in the
// query string; the screen also has a fragment.
const traceFilter = JSON.stringify([
  {
    column_id: "CUSTNAME7Q",
    filter_config: { filter_op: "OPERANDX9", filter_value: "PREDZ4K" },
  },
]);
const QUERY =
  `?primaryTraceFilter=${encodeURIComponent(traceFilter)}` +
  `&selectedPrimaryGraphEvals=${encodeURIComponent('["GRAPHEVALJ2"]')}`;
const PROJECT = "/dashboard/observe/synthetic-project-PROJM3";
// A customer's own end-user ID (it can be an email) and trace ID, as the
// user and trace screens put them in the path.
const USER_PATH = `/dashboard/users/${encodeURIComponent(
  "cust.USERMAILQ7+1@example.test",
)}`;
const TRACE_PATH = `${PROJECT}/trace/trace-TRACEIDM4-0001`;
const LINK_PATH = `${PROJECT}/graphs`;

const PAGE = {
  tracing: `${ORIGIN}/dashboard/observe/:id/llm-tracing`,
  sessions: `${ORIGIN}/dashboard/observe/:id/sessions`,
  user: `${ORIGIN}/dashboard/users/:id`,
  trace: `${ORIGIN}/dashboard/observe/:id/trace/:id`,
};

// Properties the library adds that the hook must pass through unchanged.
const SDK_PROPERTIES = [
  "$session_id",
  "$window_id",
  "$pageview_id",
  "$lib",
  "$lib_version",
  "$device_id",
  "distinct_id",
  "token",
  "$host",
  "$referring_domain",
];

describe("PostHog page addresses on the wire", () => {
  it("sends every page address as origin + route template, with no screen state", async () => {
    window.history.replaceState(
      null,
      "",
      `${PROJECT}/llm-tracing${QUERY}#frag-HASHMARK5`,
    );
    Object.defineProperty(document, "referrer", {
      configurable: true,
      get: () => REFERRER,
    });
    setAnalyticsRoutes(WIRE_ROUTES);

    initPostHog();
    const beforeHook = recordEventsBeforeHook(posthog);
    loadRemoteConfig();
    await wait(50);

    identifyPostHogUser({
      id: "synthetic-user-31c7",
      email: "synthetic-user@example.test",
      name: "Synthetic User",
      organization: { id: "synthetic-org-08aa", name: "Synthetic Org" },
      default_workspace_id: "synthetic-workspace-5f20",
    });

    const link = document.createElement("a");
    link.href = `${LINK_PATH}?linkState=HREFQ8#HASHMARK5`;
    link.textContent = "Open graphs";
    link.addEventListener("click", (event) => event.preventDefault());
    document.body.appendChild(link);
    link.dispatchEvent(
      new MouseEvent("click", { bubbles: true, cancelable: true }),
    );

    trackPostHogEvent("synthetic_custom_event", { plan: "team" });

    window.history.pushState(null, "", `${PROJECT}/sessions${QUERY}`);
    await wait(50);
    window.history.pushState(null, "", `${USER_PATH}?tab=USERTABQ2`);
    await wait(50);
    window.history.pushState(null, "", `${TRACE_PATH}${QUERY}`);
    await wait(50);

    window.dispatchEvent(
      new Event("onpagehide" in self ? "pagehide" : "unload"),
    );
    await wait(50);

    const decoded = decodeRequests(transport.requests);
    const events = eventsIn(decoded);
    expect(events.map(({ event }) => event)).toEqual(
      expect.arrayContaining([
        "$pageview",
        "$identify",
        "$autocapture",
        "synthetic_custom_event",
        "$pageleave",
      ]),
    );
    const flagRequests = decoded.filter(isFlagsRequest);
    expect(flagRequests.length).toBeGreaterThan(0);

    // Nothing from the query strings, fragments or path values reaches
    // PostHog: not in any request address, request body, or loaded script.
    expectNoMarkers(decoded);

    const byName = (name: string) =>
      events.filter(({ event }) => event === name);
    const pageviews = byName("$pageview").map(({ properties }) => properties);
    expect(pageviews.map((p) => p.$current_url)).toEqual([
      PAGE.tracing,
      PAGE.sessions,
      PAGE.user,
      PAGE.trace,
    ]);
    expect(pageviews[2]).toMatchObject({ $pathname: "/dashboard/users/:id" });
    expect(pageviews[3]).toMatchObject({
      $pathname: "/dashboard/observe/:id/trace/:id",
      $prev_pageview_pathname: "/dashboard/users/:id",
    });
    expect(byName("synthetic_custom_event")[0].properties).toMatchObject({
      $current_url: PAGE.tracing,
      $pathname: "/dashboard/observe/:id/llm-tracing",
      $referrer: REFERRER_ORIGIN,
      plan: "team",
    });
    expect(byName("$pageleave")[0].properties.$current_url).toBe(PAGE.trace);
    events.forEach(({ properties }) => {
      expect(Object.values(PAGE)).toContain(properties.$current_url);
    });

    const click = byName("$autocapture")[0].properties;
    expect(click.$elements_chain).toContain(
      'attr__href="/dashboard/observe/:id/graphs"',
    );

    expect(byName("$identify")[0].$set_once).toMatchObject({
      $initial_current_url: PAGE.tracing,
      $initial_pathname: "/dashboard/observe/:id/llm-tracing",
      $initial_referrer: REFERRER_ORIGIN,
    });

    const flagPerson = (
      flagRequests.at(-1)?.json as { person_properties?: unknown }
    )?.person_properties;
    expect(flagPerson).toMatchObject({
      $initial_current_url: PAGE.tracing,
      $initial_pathname: "/dashboard/observe/:id/llm-tracing",
      $initial_referrer: REFERRER_ORIGIN,
    });

    // The hook keeps every property the library added: the same keys, and
    // the session, window, page view and library values unchanged.
    expect(events.every(({ uuid }) => typeof uuid === "string")).toBe(true);
    events.forEach((sent) => {
      const built = beforeHook.find(({ uuid }) => uuid === sent.uuid);
      expect(built, `${sent.event} seen before the hook`).toBeDefined();
      expect(Object.keys(sent.properties).sort()).toEqual(
        Object.keys(built?.properties ?? {}).sort(),
      );
      SDK_PROPERTIES.forEach((key) => {
        expect(sent.properties[key], `${sent.event} ${key}`).toEqual(
          built?.properties[key],
        );
      });
    });
    pageviews.forEach((properties) => {
      expect(properties).toMatchObject({
        $lib: "web",
        $session_id: expect.any(String),
        $window_id: expect.any(String),
        $pageview_id: expect.any(String),
      });
    });
  });
});
