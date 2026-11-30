import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CaptureResult } from "posthog-js";
import type { RouteObject } from "react-router-dom";
import {
  setAnalyticsRoutes,
  setStartupAnalyticsRoutes,
} from "../analyticsRouteRegistry";
import {
  projectEventPageAddresses,
  projectFlagPersonAddresses,
  projectPageAddress,
  projectPathname,
} from "../posthog-page-address";

const ORIGIN = window.location.origin;
const STATE = `?primaryTraceFilter=${encodeURIComponent(
  '[{"column_id":"CUSTNAME7Q"}]',
)}#frag-HASHMARK5`;
const USER_ID = encodeURIComponent("cust.USERMAILQ7@example.test");

// No catch-all route, so an unknown path has no match.
const ROUTES: RouteObject[] = [
  {
    path: "/dashboard",
    children: [
      { path: "develop" },
      { path: "users/:userId" },
      { path: "observe/:observeId/trace/:traceId" },
      { path: "observe/:observeId", children: [{ path: "llm-tracing" }] },
    ],
  },
  { path: "/a" },
  { path: "/b" },
  { path: "/c" },
  { path: "/graphs" },
];

let unregister: () => void;
beforeEach(() => {
  unregister = setAnalyticsRoutes(ROUTES);
});
afterEach(() => {
  unregister();
});

const event = (overrides: Partial<CaptureResult>): CaptureResult => ({
  uuid: "synthetic-uuid",
  event: "$pageview",
  properties: {},
  ...overrides,
});

describe("projectPageAddress", () => {
  it.each([
    [
      `${ORIGIN}/dashboard/observe/p1/llm-tracing${STATE}`,
      `${ORIGIN}/dashboard/observe/:id/llm-tracing`,
    ],
    [
      `${ORIGIN}/dashboard/users/${USER_ID}?tab=1`,
      `${ORIGIN}/dashboard/users/:id`,
    ],
    [
      `${ORIGIN}/dashboard/observe/p1/trace/trace-TRACEIDM4${STATE}`,
      `${ORIGIN}/dashboard/observe/:id/trace/:id`,
    ],
    [`/dashboard/users/${USER_ID}${STATE}`, "/dashboard/users/:id"],
    ["/dashboard/develop", "/dashboard/develop"],
    [`//${window.location.host}/a?x=1`, `//${window.location.host}/a`],
  ])("sends %s as %s", (address, expected) => {
    expect(projectPageAddress(address)).toBe(expected);
  });

  it.each([
    ["https://search.example.test/r?q=REFQ3", "https://search.example.test"],
    ["http://localhost:9/dashboard/develop", "http://localhost:9"],
    ["//cdn.example.test/a?x=1", "//cdn.example.test"],
  ])(
    "sends only the origin of the other site's address %s",
    (address, expected) => {
      expect(projectPageAddress(address)).toBe(expected);
    },
  );

  it("drops a path that matches no registered route", () => {
    expect(projectPageAddress(`${ORIGIN}/unknown/${USER_ID}?x=1`)).toBe(ORIGIN);
    expect(projectPageAddress(`/unknown/${USER_ID}`)).toBe("");
  });

  it("reports an unknown path as the catch-all route's template", () => {
    setAnalyticsRoutes([...ROUTES, { path: "*" }]);
    expect(projectPageAddress(`${ORIGIN}/unknown/${USER_ID}`)).toBe(
      `${ORIGIN}/:id`,
    );
  });

  it("drops every path until the router has registered its routes", () => {
    unregister();
    expect(projectPageAddress(`${ORIGIN}/dashboard/develop?x=1`)).toBe(ORIGIN);
    expect(projectPathname("/dashboard/develop")).toBe("");
  });

  it("uses the startup tree until the router has registered its routes", () => {
    unregister();
    const unsetStartup = setStartupAnalyticsRoutes([
      { path: "/dashboard", children: [{ path: "users/:userId" }] },
      { path: "*" },
    ]);
    try {
      expect(projectPageAddress(`${ORIGIN}/dashboard/users/${USER_ID}`)).toBe(
        `${ORIGIN}/dashboard/users/:id`,
      );
      expect(projectPathname("/dashboard/develop")).toBe("/:id");

      // The committed tree takes over, and the startup tree is used again
      // only if the router unregisters it.
      const unregisterCommitted = setAnalyticsRoutes(ROUTES);
      expect(projectPathname("/dashboard/develop")).toBe("/dashboard/develop");
      unregisterCommitted();
      expect(projectPathname("/dashboard/develop")).toBe("/:id");
    } finally {
      unsetStartup();
    }
    expect(projectPathname("/dashboard/develop")).toBe("");
  });

  it.each([
    ["/shared/SYNTHETIC-LINK-CODE-9c2a?view=1", "/shared/:token"],
    [
      `${ORIGIN}/auth/jwt/verify/synthetic-user/SYNTHETIC-CODE#x`,
      `${ORIGIN}/auth/jwt/verify/:uuid/:token`,
    ],
  ])(
    "reports the one-time-code link %s by its route pattern",
    (address, expected) => {
      expect(projectPageAddress(address)).toBe(expected);
      unregister();
      expect(projectPageAddress(address)).toBe(expected);
    },
  );

  it.each([
    "$direct",
    "shared/platform",
    "",
    "not a url ?x=1",
    "mailto:a@example.test?subject=x",
  ])("leaves the text %j unchanged", (text) => {
    expect(projectPageAddress(text)).toBe(text);
  });
});

describe("projectEventPageAddresses", () => {
  it("projects addresses in properties, $set and $set_once and keeps the rest", () => {
    const sent = projectEventPageAddresses(
      event({
        properties: {
          $current_url: `${ORIGIN}/dashboard/users/${USER_ID}${STATE}`,
          $pathname: `/dashboard/users/${USER_ID}`,
          $referrer: "https://search.example.test/r?q=REFQ3",
          $referring_domain: "search.example.test",
          $session_entry_url: `${ORIGIN}/a${STATE}`,
          $session_entry_pathname: "/shared/SYNTHETIC-LINK-CODE-1",
          $prev_pageview_pathname: "/dashboard/observe/p1/trace/t1",
          $external_click_url: "https://docs.example.test/p?ref=HREFQ8",
          $session_id: "synthetic-session",
          $window_id: "synthetic-window",
          utm_source: "newsletter",
          plan: "team",
          count: 3,
          $web_vitals_LCP_event: {
            name: "LCP",
            $current_url: `${ORIGIN}/a${STATE}`,
          },
        },
        $set: { email: "synthetic@example.test" },
        $set_once: {
          $initial_current_url: `${ORIGIN}/a${STATE}`,
          $initial_pathname: "/a",
          $initial_referrer: "$direct",
          $current_url: `${ORIGIN}/a${STATE}`,
        },
      }),
    );

    expect(sent?.event).toBe("$pageview");
    expect(sent?.properties).toEqual({
      $current_url: `${ORIGIN}/dashboard/users/:id`,
      $pathname: "/dashboard/users/:id",
      $referrer: "https://search.example.test",
      $referring_domain: "search.example.test",
      $session_entry_url: `${ORIGIN}/a`,
      $session_entry_pathname: "/shared/:token",
      $prev_pageview_pathname: "/dashboard/observe/:id/trace/:id",
      $external_click_url: "https://docs.example.test",
      $session_id: "synthetic-session",
      $window_id: "synthetic-window",
      utm_source: "newsletter",
      plan: "team",
      count: 3,
      $web_vitals_LCP_event: {
        name: "LCP",
        $current_url: `${ORIGIN}/a`,
      },
    });
    expect(sent?.$set).toEqual({ email: "synthetic@example.test" });
    expect(sent?.$set_once).toEqual({
      $initial_current_url: `${ORIGIN}/a`,
      $initial_pathname: "/a",
      $initial_referrer: "$direct",
      $current_url: `${ORIGIN}/a`,
    });
  });

  it("projects link targets in autocapture element data", () => {
    window.history.replaceState(null, "", `/dashboard/users/${USER_ID}?t=1`);
    const sent = projectEventPageAddresses(
      event({
        event: "$autocapture",
        properties: {
          $elements: [
            { tag_name: "a", attr__href: "/graphs?linkState=HREFQ8#top" },
            { tag_name: "a", attr__href: "?tab=HREFQ8" },
            { tag_name: "a", attr__href: "mailto:cust@example.test?x=1" },
            { tag_name: "a", attr__href: "https://docs.example.test/p?x" },
            { tag_name: "div", attr__class: "row" },
          ],
          $elements_chain:
            'a:attr__href="/graphs?linkState=HREFQ8"href="?tab=HREFQ8"nth-child="1";a:href="https://docs.example.test/p";div.row:nth-child="2"',
        },
      }),
    );
    window.history.replaceState(null, "", "/");

    expect(sent?.properties.$elements).toEqual([
      { tag_name: "a", attr__href: "/graphs" },
      { tag_name: "a", attr__href: "/dashboard/users/:id" },
      { tag_name: "a", attr__href: "mailto:" },
      { tag_name: "a", attr__href: "https://docs.example.test" },
      { tag_name: "div", attr__class: "row" },
    ]);
    expect(sent?.properties.$elements_chain).toBe(
      'a:attr__href="/graphs"href="/dashboard/users/:id"nth-child="1";a:href="https://docs.example.test";div.row:nth-child="2"',
    );
  });

  it("merges heatmap data recorded on the same page", () => {
    const sent = projectEventPageAddresses(
      event({
        event: "$$heatmap",
        properties: {
          $heatmap_data: {
            [`${ORIGIN}/dashboard/users/u1?x=1`]: [{ x: 1 }],
            [`${ORIGIN}/dashboard/users/u2?x=2`]: [{ x: 2 }],
          },
        },
      }),
    );

    expect(sent?.properties.$heatmap_data).toEqual({
      [`${ORIGIN}/dashboard/users/:id`]: [{ x: 1 }, { x: 2 }],
    });
  });

  it("projects the page address in replay meta and page records only", () => {
    const fullSnapshot = { type: 2, data: "compressed", timestamp: 2 };
    const sent = projectEventPageAddresses(
      event({
        event: "$snapshot",
        properties: {
          $snapshot_data: [
            {
              type: 4,
              data: { href: `${ORIGIN}/dashboard/users/${USER_ID}`, width: 1 },
              timestamp: 1,
            },
            fullSnapshot,
            {
              type: 5,
              data: {
                tag: "$pageview",
                payload: { href: `${ORIGIN}/b${STATE}` },
              },
              timestamp: 3,
            },
            {
              type: 5,
              data: { tag: "$url_changed", payload: { href: "/c?x=1" } },
              timestamp: 4,
            },
          ],
          $session_id: "s",
        },
      }),
    );

    expect(sent?.properties.$snapshot_data).toEqual([
      {
        type: 4,
        data: { href: `${ORIGIN}/dashboard/users/:id`, width: 1 },
        timestamp: 1,
      },
      fullSnapshot,
      {
        type: 5,
        data: { tag: "$pageview", payload: { href: `${ORIGIN}/b` } },
        timestamp: 3,
      },
      {
        type: 5,
        data: { tag: "$url_changed", payload: { href: "/c" } },
        timestamp: 4,
      },
    ]);
  });

  it("projects the document's navigation timing in replay network records", () => {
    // A network plugin record as the recorder adds it when performance
    // capture is on: the document's navigation entry is named after the page
    // address; API and asset timings are left as recorded.
    const navigation = {
      name: `${ORIGIN}/dashboard/users/${USER_ID}${STATE}`,
      entryType: "navigation",
      initiatorType: "navigation",
      startTime: 0,
      duration: 812,
      isInitial: true,
    };
    const resource = {
      name: "https://api.example.test/model-hub/v1/rows/?page=2",
      entryType: "resource",
      initiatorType: "fetch",
      startTime: 900,
    };
    const serverTiming = { name: "db", entryType: "serverTiming" };
    const sent = projectEventPageAddresses(
      event({
        event: "$snapshot",
        properties: {
          $snapshot_data: [
            {
              type: 6,
              data: {
                plugin: "rrweb/network@1",
                payload: {
                  requests: [navigation, resource, serverTiming],
                  isInitial: true,
                },
              },
              timestamp: 5,
            },
            {
              type: 6,
              data: {
                plugin: "rrweb/console@1",
                payload: { level: "log", payload: ["x"] },
              },
              timestamp: 6,
            },
          ],
        },
      }),
    );

    const [network, consoleRecord] = sent?.properties.$snapshot_data as {
      data: { payload: { requests?: unknown[] } };
    }[];
    expect(network.data.payload.requests).toEqual([
      { ...navigation, name: `${ORIGIN}/dashboard/users/:id` },
      resource,
      serverTiming,
    ]);
    expect(network.data.payload).toMatchObject({ isInitial: true });
    expect(consoleRecord).toEqual({
      type: 6,
      data: {
        plugin: "rrweb/console@1",
        payload: { level: "log", payload: ["x"] },
      },
      timestamp: 6,
    });
  });

  it("does not change the event it is given and passes null through", () => {
    const original = event({
      properties: { $current_url: `${ORIGIN}/a${STATE}` },
    });
    const copy = structuredClone(original);
    projectEventPageAddresses(original);
    expect(original).toEqual(copy);
    expect(projectEventPageAddresses(null)).toBeNull();
  });
});

describe("projectFlagPersonAddresses", () => {
  type FlagInstance = Parameters<typeof projectFlagPersonAddresses>[0];
  const instance = (stored: Record<string, unknown>) => {
    const setPersonPropertiesForFlags = vi.fn();
    const ph = {
      setPersonPropertiesForFlags,
      get_property: (key: string) => stored[key],
    } as unknown as FlagInstance;
    return { ph, setPersonPropertiesForFlags };
  };

  it("sets the stored first page address and referrer as origin + template, without reloading flags", () => {
    const { ph, setPersonPropertiesForFlags } = instance({
      $initial_person_info: {
        r: "https://search.example.test/r?q=REFQ3",
        u: `${ORIGIN}/dashboard/users/${USER_ID}${STATE}`,
      },
    });
    projectFlagPersonAddresses(ph);
    expect(setPersonPropertiesForFlags).toHaveBeenCalledWith(
      {
        $initial_referrer: "https://search.example.test",
        $initial_current_url: `${ORIGIN}/dashboard/users/:id`,
        $initial_pathname: "/dashboard/users/:id",
      },
      false,
    );
  });

  it("sends only the origin of a first page on another site, or before routes are registered", () => {
    const other = instance({
      $initial_person_info: {
        r: "$direct",
        u: "https://www.example.test/blog/post?x=1",
      },
    });
    projectFlagPersonAddresses(other.ph);
    expect(other.setPersonPropertiesForFlags).toHaveBeenCalledWith(
      {
        $initial_referrer: "$direct",
        $initial_current_url: "https://www.example.test",
        $initial_pathname: "",
      },
      false,
    );

    unregister();
    const early = instance({
      $initial_person_info: { r: "$direct", u: `${ORIGIN}/dashboard/develop` },
    });
    projectFlagPersonAddresses(early.ph);
    expect(early.setPersonPropertiesForFlags).toHaveBeenCalledWith(
      {
        $initial_referrer: "$direct",
        $initial_current_url: ORIGIN,
        $initial_pathname: "",
      },
      false,
    );
  });

  it("does nothing when the flag person properties already match or nothing is stored", () => {
    const current = instance({
      $initial_person_info: {
        r: "$direct",
        u: `${ORIGIN}/a?x=1`,
      },
      $stored_person_properties: {
        $initial_referrer: "$direct",
        $initial_current_url: `${ORIGIN}/a`,
        $initial_pathname: "/a",
      },
    });
    projectFlagPersonAddresses(current.ph);
    expect(current.setPersonPropertiesForFlags).not.toHaveBeenCalled();

    const empty = instance({});
    projectFlagPersonAddresses(empty.ph);
    expect(empty.setPersonPropertiesForFlags).not.toHaveBeenCalled();
  });
});
