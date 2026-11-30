// The app's real start-up order: main.jsx starts PostHog before the first
// render, and the Router registers its routes only after the deployment mode
// has loaded (/api/deployment-info/). The library sends its first page view a
// millisecond after it starts, so that page view, and events the user causes
// while the request is in flight, are reported by the startup route tree
// PostHog was initialised with.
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

import { identifyPostHogUser, initPostHog, posthog } from "../posthog";

const USER_PATH = `/dashboard/users/${encodeURIComponent(
  "cust.USERMAILQ7+1@example.test",
)}`;
const USER_STATE =
  `?primaryTraceFilter=${encodeURIComponent('[{"column_id":"CUSTNAME7Q"}]')}` +
  "#frag-HASHMARK5";
const PROJECT = "/dashboard/observe/synthetic-project-PROJM3";
const TRACE_PATH = `${PROJECT}/trace/trace-TRACEIDM4-0001`;

const PAGE = {
  user: `${ORIGIN}/dashboard/users/:id`,
  trace: `${ORIGIN}/dashboard/observe/:id/trace/:id`,
};

// How long the deployment-mode request takes before the Router commits.
const DEPLOYMENT_INFO_MS = 300;

describe("PostHog first page view in the app's start-up order", () => {
  it("sends the first page view as origin + route template before the Router registers its routes", async () => {
    window.history.replaceState(null, "", `${USER_PATH}${USER_STATE}`);
    Object.defineProperty(document, "referrer", {
      configurable: true,
      get: () => REFERRER,
    });

    // main.jsx: PostHog starts first, with the startup tree.
    initPostHog({ routes: WIRE_ROUTES });
    const beforeHook = recordEventsBeforeHook(posthog);
    loadRemoteConfig();
    await wait(20);

    // The signed-in user's details can arrive before the deployment mode.
    identifyPostHogUser({
      id: "synthetic-user-31c7",
      email: "synthetic-user@example.test",
      name: "Synthetic User",
      organization: { id: "synthetic-org-08aa", name: "Synthetic Org" },
      default_workspace_id: "synthetic-workspace-5f20",
    });
    const link = document.createElement("a");
    link.href = `${TRACE_PATH}?linkState=HREFQ8#HASHMARK5`;
    link.textContent = "Open trace";
    link.addEventListener("click", (event) => event.preventDefault());
    document.body.appendChild(link);
    link.dispatchEvent(
      new MouseEvent("click", { bubbles: true, cancelable: true }),
    );
    await wait(DEPLOYMENT_INFO_MS);

    // These were all captured before the Router registered its routes.
    expect(beforeHook.map(({ event }) => event)).toEqual(
      expect.arrayContaining(["$pageview", "$identify", "$autocapture"]),
    );
    const firstSent = eventsIn(decodeRequests(transport.requests)).find(
      ({ event }) => event === "$pageview",
    );
    expect(firstSent?.properties).toMatchObject({
      $current_url: PAGE.user,
      $pathname: "/dashboard/users/:id",
    });

    // Router: the deployment mode has loaded and the routes are committed.
    const unregister = setAnalyticsRoutes([...WIRE_ROUTES]);
    window.history.pushState(null, "", `${TRACE_PATH}?x=TRACEIDM4`);
    await wait(50);
    window.dispatchEvent(
      new Event("onpagehide" in self ? "pagehide" : "unload"),
    );
    await wait(50);
    unregister();

    const decoded = decodeRequests(transport.requests);
    const events = eventsIn(decoded);
    const byName = (name: string) =>
      events.filter(({ event }) => event === name);

    // One page view per page: none held back, none sent twice.
    const pageviews = byName("$pageview").map(({ properties }) => properties);
    expect(pageviews.map((p) => [p.$current_url, p.$pathname])).toEqual([
      [PAGE.user, "/dashboard/users/:id"],
      [PAGE.trace, "/dashboard/observe/:id/trace/:id"],
    ]);
    expect(pageviews[0]).toMatchObject({ $referrer: REFERRER_ORIGIN });
    expect(pageviews[1]).toMatchObject({
      $prev_pageview_pathname: "/dashboard/users/:id",
      $prev_pageview_id: pageviews[0].$pageview_id,
    });

    expect(byName("$identify")[0].$set_once).toMatchObject({
      $initial_current_url: PAGE.user,
      $initial_pathname: "/dashboard/users/:id",
      $initial_referrer: REFERRER_ORIGIN,
    });
    const click = byName("$autocapture")[0].properties;
    expect(click).toMatchObject({
      $current_url: PAGE.user,
      $pathname: "/dashboard/users/:id",
    });
    expect(click.$elements_chain).toContain(
      'attr__href="/dashboard/observe/:id/trace/:id"',
    );
    expect(byName("$pageleave")[0].properties.$current_url).toBe(PAGE.trace);

    // Flag requests sent after the first event carry the first page address.
    const flagPeople = decoded
      .filter(isFlagsRequest)
      .map(
        ({ json }) =>
          (json as { person_properties?: Record<string, unknown> })
            ?.person_properties ?? {},
      )
      .filter((person) => "$initial_current_url" in person);
    expect(flagPeople.length).toBeGreaterThan(0);
    flagPeople.forEach((person) => {
      expect(person).toMatchObject({
        $initial_current_url: PAGE.user,
        $initial_pathname: "/dashboard/users/:id",
      });
    });

    expectNoMarkers(decoded);
  });
});
