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
// Written in two parts: a script URL as one text trips the no-script-url rule.
const SCRIPT_SCHEME = "java" + "script:";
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

  it.each(["$direct", ""])("leaves the text %j unchanged", (text) => {
    expect(projectPageAddress(text)).toBe(text);
  });

  it.each([
    "shared/platform",
    "not a url ?x=1",
    "mailto:a@example.test?subject=x",
    `${SCRIPT_SCHEME}alert(1)`,
    "ftp://h.example.test/x?t=Q",
    "$directly",
    " $direct",
  ])(
    "sends the text %j, which is not an address, as an empty string",
    (text) => {
      expect(projectPageAddress(text)).toBe("");
    },
  );
});

// http(s) and protocol-relative addresses that new URL() rejects: a port
// that is not a number, an unclosed or invalid IPv6 host, and no host. The
// query of each holds a marker that must never be sent.
const UNPARSEABLE = [
  "https://host:port/reset?token=TOKMARK1",
  "http://[bad/x?q=TOKMARK2",
  "//[bad]/p?q=TOKMARK3",
  "https:///?x=TOKMARK4",
];

describe("addresses that cannot be parsed", () => {
  it.each(UNPARSEABLE)("new URL() rejects %s", (address) => {
    const absolute = address.startsWith("//")
      ? `${window.location.protocol}${address}`
      : address;
    expect(() => new URL(absolute)).toThrow();
  });

  it.each(UNPARSEABLE)("sends nothing of %s", (address) => {
    expect(projectPageAddress(address)).toBe("");
  });

  it("sends nothing of them anywhere the hook finds a page address", () => {
    const [port, ipv6, protocolRelative, noHost] = UNPARSEABLE;
    const sent = projectEventPageAddresses(
      event({
        event: "$autocapture",
        properties: {
          $current_url: port,
          $referrer: ipv6,
          $session_entry_url: protocolRelative,
          $external_click_url: noHost,
          href: port,
          $elements: [
            { tag_name: "a", attr__href: port },
            { tag_name: "a", attr__href: ipv6 },
            { tag_name: "a", href: protocolRelative },
            { tag_name: "a", href: noHost },
          ],
          $elements_chain: `a:href="${port}"attr__href="${ipv6}"nth-child="1";a:attr__href="${protocolRelative}"href="${noHost}"`,
          $heatmap_data: {
            [port]: [{ x: 1 }],
            [protocolRelative]: [{ x: 2 }],
          },
          $snapshot_data: [
            { type: 4, data: { href: ipv6, width: 1 }, timestamp: 1 },
            {
              type: 5,
              data: { tag: "$url_changed", payload: { href: noHost } },
              timestamp: 2,
            },
            {
              type: 6,
              data: {
                plugin: "rrweb/network@1",
                payload: {
                  requests: [
                    { name: port, entryType: "navigation", startTime: 0 },
                  ],
                },
              },
              timestamp: 3,
            },
          ],
        },
        $set_once: { $initial_current_url: protocolRelative },
      }),
    );

    expect(sent?.properties).toEqual({
      $current_url: "",
      $referrer: "",
      $session_entry_url: "",
      $external_click_url: "",
      href: "",
      $elements: [
        { tag_name: "a", attr__href: "" },
        { tag_name: "a", attr__href: "" },
        { tag_name: "a", href: "" },
        { tag_name: "a", href: "" },
      ],
      $elements_chain:
        'a:href=""attr__href=""nth-child="1";a:attr__href=""href=""',
      $heatmap_data: { "": [{ x: 1 }, { x: 2 }] },
      $snapshot_data: [
        { type: 4, data: { href: "", width: 1 }, timestamp: 1 },
        {
          type: 5,
          data: { tag: "$url_changed", payload: { href: "" } },
          timestamp: 2,
        },
        {
          type: 6,
          data: {
            plugin: "rrweb/network@1",
            payload: {
              requests: [{ name: "", entryType: "navigation", startTime: 0 }],
            },
          },
          timestamp: 3,
        },
      ],
    });
    expect(sent?.$set_once).toEqual({ $initial_current_url: "" });
    expect(JSON.stringify(sent)).not.toMatch(/TOKMARK/);
  });

  it("keeps the no-referrer text and other properties, and empties text that is not an address", () => {
    const sent = projectEventPageAddresses(
      event({
        properties: {
          $referrer: "$direct",
          $current_url: "not a url ?x=1",
          $initial_referrer: "shared/platform",
          plan: "team",
        },
      }),
    );
    expect(sent?.properties).toEqual({
      $referrer: "$direct",
      $current_url: "",
      $initial_referrer: "",
      plan: "team",
    });
  });
});

describe("pathname values", () => {
  // A pathname value is a path, never an address: "//hostmark5/..." is the
  // path "//hostmark5/...", not the host "hostmark5". The markers are lower
  // case because a host would be sent in lower case.
  const PATHNAME_KEYS = [
    "$pathname",
    "$prev_pageview_pathname",
    "$session_entry_pathname",
  ];

  it.each([
    ["//hostmark5/dashboard/users/x", ""],
    ["//hostmark6", ""],
    ["//hostmark5/dashboard/users/x?q=TOKMARK1#frag-HASHMARK5", ""],
    [`/dashboard/users/${encodeURIComponent("a@b")}`, "/dashboard/users/:id"],
    ["/dashboard/users/a%40b?x=TOKMARK1", "/dashboard/users/:id"],
    ["shared/platform", ""],
  ])("sends the pathname %s as %j", (pathname, expected) => {
    const properties = Object.fromEntries(
      PATHNAME_KEYS.map((key) => [key, pathname]),
    );
    const sent = projectEventPageAddresses(
      event({ properties, $set_once: { $initial_pathname: pathname } }),
    );
    expect(sent?.properties).toEqual(
      Object.fromEntries(PATHNAME_KEYS.map((key) => [key, expected])),
    );
    expect(sent?.$set_once).toEqual({ $initial_pathname: expected });
  });

  it("reports a // pathname by the catch-all route's template, never by its first segment", () => {
    const unregisterCatchAll = setAnalyticsRoutes([...ROUTES, { path: "*" }]);
    try {
      const sent = projectEventPageAddresses(
        event({
          properties: {
            $pathname: "//hostmark5/dashboard/users/x",
            $prev_pageview_pathname: "//hostmark6",
            $current_url: `${ORIGIN}//hostmark5/dashboard/users/x?q=TOKMARK1`,
          },
          $set_once: { $initial_pathname: "//hostmark6" },
        }),
      );
      expect(sent?.properties).toEqual({
        $pathname: "/:id",
        $prev_pageview_pathname: "/:id",
        $current_url: `${ORIGIN}/:id`,
      });
      expect(sent?.$set_once).toEqual({ $initial_pathname: "/:id" });
      expect(JSON.stringify(sent)).not.toMatch(/hostmark|TOKMARK/i);
    } finally {
      unregisterCatchAll();
    }
  });
});

// Addresses a URL parser reads differently from a plain "scheme://host/path":
// the query of each holds a marker ending in Q<number>, and none may be sent.
describe("addresses written in unusual ways", () => {
  const HOST = "h.example.test";
  const IDN_HOST = "xn--bcher-kva.example.test";

  it.each([
    // Leading and trailing controls and spaces are ignored by the parser.
    [` ${ORIGIN}/a?t=SPQ1 `, `${ORIGIN}/a`],
    [" https://h:99999/?t=SPQ2", ""],
    ["\u0000https://[::1/?t=NULQ3", ""],
    ["\u0001 http://h.example.test/a?t=CTLQ4", "http://h.example.test"],
    // Tabs and line breaks are removed wherever they are.
    ["ht\ttp://h.example.test/a\n?t=TABQ5", "http://h.example.test"],
    ["/\t/h.example.test/a?t=TABQ6", `//${HOST}`],
    ["/\n/h.example.test/a?t=TABQ6", `//${HOST}`],
    // Protocol-relative addresses, with backslashes for slashes.
    [" //h.example.test/a?t=SPQ7", `//${HOST}`],
    ["\\\\h.example.test/a?t=BSQ8", `//${HOST}`],
    ["\\/h.example.test/a?t=BSQ9", `//${HOST}`],
    ["/\\h.example.test/a?t=BSQ10", `//${HOST}`],
    ["https:\\\\h.example.test/a?t=BSQ11", "https://h.example.test"],
    // User info is never sent, on this origin or on another.
    ["//USERQ12:PASSQ12@h.example.test/x", `//${HOST}`],
    ["https://USERQ12:PASSQ12@h.example.test/x?t=Q", "https://h.example.test"],
    [`http://USERQ12:PASSQ12@${window.location.host}/a?t=Q`, `${ORIGIN}/a`],
    // A host that is not ASCII is sent the way the browser writes it.
    ["//bücher.example.test/x?t=IDNQ13", `//${IDN_HOST}`],
    ["https://BÜCHER.example.test/x", `https://${IDN_HOST}`],
    // "scheme:path" without slashes is not an address.
    ["https:user-123/profile?t=Q14", ""],
    ["https:/user-123/x?t=Q14", ""],
  ])("sends the address %j as %j", (address, expected) => {
    expect(projectPageAddress(address)).toBe(expected);
  });

  it.each([
    [" /dashboard/users/a?t=SPQ15", "/dashboard/users/:id"],
    ["/dashboard/develop?t=Q15", "/dashboard/develop"],
    ["/dashboard/users/a%40b?t=Q15#frag", "/dashboard/users/:id"],
  ])("sends the path %j as %j", (address, expected) => {
    expect(projectPageAddress(address)).toBe(expected);
  });
});

describe("link targets", () => {
  const link = (href: string, key = "attr__href") =>
    projectEventPageAddresses(
      event({
        event: "$autocapture",
        properties: { $elements: [{ tag_name: "a", [key]: href }] },
      }),
    )?.properties.$elements as Record<string, unknown>[];

  afterEach(() => {
    window.history.replaceState(null, "", "/");
  });

  it.each([
    // Resolved against this page as the browser resolves them.
    ["/graphs?linkState=Q1#top", "/graphs"],
    ["?tab=Q2", "/dashboard/users/:id"],
    ["", ""],
    [" /graphs?t=Q3", "/graphs"],
    [`${ORIGIN}/graphs?t=Q4`, `${ORIGIN}/graphs`],
    ["//h.example.test/p?t=Q5", "//h.example.test"],
    [" \\\\h.example.test/p?t=Q6", "//h.example.test"],
    ["/\\h.example.test/p?t=Q7", "//h.example.test"],
    ["//USERQ8:PASSQ8@h.example.test/x?t=Q", "//h.example.test"],
    ["https://USERQ8:PASSQ8@h.example.test/x?t=Q", "https://h.example.test"],
    [
      "https://bücher.example.test/x?t=Q9",
      "https://xn--bcher-kva.example.test",
    ],
    // "scheme:path" on this page's scheme is a path on this page. On the
    // other scheme the browser reads the path's first segment as a host:
    // that is text from the link, not a site, and nothing is sent.
    ["http:user-123/profile?t=Q10", "/:id"],
    ["http:/user-123/x?t=Q10", "/:id"],
    ["https:user-123/profile?t=Q10", ""],
    ["https:/user-123/x?t=Q10", ""],
    ["HTTPS:user-123/x?t=Q10", ""],
    ["https:\\user-123/x?t=Q10", ""],
    // Written as an absolute address (backslashes for the slashes): the
    // origin is sent.
    ["https:\\\\user-123/x?t=Q10", "https://user-123"],
    // Allowlisted schemes keep only the scheme.
    ["mailto:cust@example.test?subject=Q11", "mailto:"],
    ["MailTo:cust@example.test", "mailto:"],
    ["tel:+15555550100", "tel:"],
    ["sms:+15555550100?body=Q11", "sms:"],
    [`${SCRIPT_SCHEME}alert(1)`, SCRIPT_SCHEME],
    ["data:text/html,Q12", "data:"],
    ["blob:https://h.example.test/0f3a", "blob:"],
    ["about:blank", "about:"],
    ["file:///home/u/Q12.txt", "file:"],
    ["ftp://h.example.test/Q12", "ftp:"],
    ["ws://h.example.test/Q12", "ws:"],
    ["wss://h.example.test/Q12", "wss:"],
    // Any other "word:" is part of a relative reference or an app's own
    // value, not a scheme to report.
    ["trace-7f3a9:span", ""],
    ["user.123:edit", ""],
    ["c:\\Users\\Q12", ""],
    ["chrome-extension://abc/Q12", ""],
    ["x-app+v1:open?id=Q12", ""],
    // Not an address the browser can resolve.
    [" https://h:99999/?t=Q13", ""],
    ["\u0000https://[::1/?t=Q14", ""],
    ["https://host:port/reset?token=Q15", ""],
    ["//[bad]/p?q=Q16", ""],
  ])("sends the link %j as %j", (href, expected) => {
    window.history.replaceState(null, "", `/dashboard/users/${USER_ID}?t=1`);
    unregister();
    unregister = setAnalyticsRoutes([...ROUTES, { path: "*" }]);
    expect(link(href)).toEqual([{ tag_name: "a", attr__href: expected }]);
    expect(link(href, "href")).toEqual([{ tag_name: "a", href: expected }]);
  });

  it("projects xlink:href like href", () => {
    expect(link("https://h.example.test/p?t=XQ", "attr__xlink:href")).toEqual([
      { tag_name: "a", "attr__xlink:href": "https://h.example.test" },
    ]);
    expect(link("/graphs?t=XQ", "xlink:href")).toEqual([
      { tag_name: "a", "xlink:href": "/graphs" },
    ]);
  });
});

// $elements_chain as the SDK writes it: only a quote is escaped (as \"), a
// backslash is not.
describe("$elements_chain", () => {
  const project = (chain: string) =>
    projectEventPageAddresses(
      event({
        event: "$autocapture",
        properties: { $elements_chain: chain },
      }),
    )?.properties.$elements_chain;
  const H = "https://h.example.test";

  it.each([
    [
      'a:attr__href="/graphs?q=Q1"href="/graphs?q=Q1"nth-child="1"nth-of-type="1"text="Go";div.row:nth-child="2"',
      'a:attr__href="/graphs"href="/graphs"nth-child="1"nth-of-type="1"text="Go";div.row:nth-child="2"',
    ],
    // A quote inside the address.
    [
      `a:attr__href="${H}/p?a=\\"&t=Q2"nth-child="1"`,
      `a:attr__href="${H}"nth-child="1"`,
    ],
    // A backslash and a quote inside the address.
    [
      `a:attr__href="${H}/p?a=\\\\"b&t=Q3"nth-child="1"`,
      `a:attr__href="${H}"nth-child="1"`,
    ],
    // A quote inside text is read as part of the text.
    [
      `a:attr__href="/graphs?t=Q4"nth-child="1"text="Say \\"hi\\" now";div:href="/graphs?t=Q4"`,
      `a:attr__href="/graphs"nth-child="1"text="Say \\"hi\\" now";div:href="/graphs"`,
    ],
    [
      `svg:attr__xlink:href="${H}/p?t=Q5"nth-child="1"`,
      `svg:attr__xlink:href="${H}"nth-child="1"`,
    ],
    // Text that is not an address is kept as it is.
    [
      `a:nth-child="1"text="a b";body:nth-child="2"`,
      `a:nth-child="1"text="a b";body:nth-child="2"`,
    ],
    ["", ""],
  ])("projects %s", (chain, expected) => {
    expect(project(chain)).toBe(expected);
  });

  it.each([
    // The address ends with a backslash: it cannot be told from a quote
    // inside it, and the next attribute (the second copy of the address)
    // follows. Nothing from there on is sent.
    [
      `a:attr__href="${H}/p?t=Q6\\"href="${H}/p?t=Q6\\"nth-child="1"nth-of-type="1";body:nth-child="1"`,
      'a:attr__href=""',
    ],
    [
      `a:nth-child="1"attr__href="${H}/p?t=Q7\\";body:nth-child="1"`,
      'a:nth-child="1"attr__href=""',
    ],
    [`a:attr__href="/graphs?t=Q7\\"`, 'a:attr__href=""'],
    // A value that ends with a backslash hides the link that follows it.
    [
      `a:attr__href="/graphs?t=Q8"nth-child="1"text="C:\\"attr__href="${H}/p?t=Q8"`,
      'a:attr__href="/graphs"nth-child="1"text="C:\\"attr__href=""',
    ],
    // A key that holds a quote.
    [`a:x\\"href="${H}/p?t=Q9"nth-child="1"`, 'a:x\\"href=""'],
    // A tag name or a value that ends with href=: the text after it would
    // read as a link target, and nothing of the element is kept from there.
    ['x="y:attr__href="/users/123?x"href="/users/123?x"nth-child="1"', ""],
    [
      'div:nth-child="1";x="y:attr__href="/users/123?x"href="/users/123?x"nth-child="1"',
      'div:nth-child="1"',
    ],
    [
      'a:nth-child="1"text="see href="/users/123?x"nth-child="2";body:nth-child="1"',
      'a:nth-child="1"',
    ],
    ['a:xhref=="/users/123?x"nth-child="1"', ""],
  ])(
    "sends nothing from the link on when %s cannot be read",
    (chain, expected) => {
      expect(project(chain)).toBe(expected);
    },
  );

  it.each([
    [`a:attr__href="${H}/p?t=Q10`, 'a:attr__href=""'],
    [
      `a:attr__href="/graphs?t=Q10"href="${H}/p?t=Q10`,
      'a:attr__href="/graphs"href=""',
    ],
    [`a:attr__href="/graphs?t=Q10"hr`, 'a:attr__href="/graphs"hr'],
    [
      `a:attr__href="/graphs?t=Q10"nth-child="1"text="Go`,
      'a:attr__href="/graphs"nth-child="1"text="Go',
    ],
  ])(
    "sends nothing of an address in the chain cut short %s",
    (chain, expected) => {
      expect(project(chain)).toBe(expected);
    },
  );

  it("sends no query for any length the chain is cut at", () => {
    const chain =
      `a:attr__href="${H}/p?a=\\"&t=CUTQ11\\"href="${H}/p?a=\\"&t=CUTQ11\\"nth-child="1"text="Go";` +
      `a:attr__href="/dashboard/users/CUTQ11?x=CUTQ11"nth-child="2";` +
      `a:attr__xlink:href="${H}/p?t=CUTQ11"nth-child="3";body:nth-child="1"`;
    for (let length = 0; length <= chain.length; length += 1) {
      expect(project(chain.slice(0, length)), `cut at ${length}`).not.toContain(
        "CUTQ11",
      );
    }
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

  it("projects the page address in replay meta and $pageview / $url_changed records", () => {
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

  it("projects page addresses in every replay custom record", () => {
    // $recording_started is added when a remote URL trigger matches, with the
    // page address that matched; other custom records (from the SDK or the
    // app) are projected by key: any key ending in url, href or referrer.
    const sent = projectEventPageAddresses(
      event({
        event: "$snapshot",
        properties: {
          $snapshot_data: [
            {
              type: 5,
              data: {
                tag: "$recording_started",
                payload: {
                  reason: "url_trigger_matched",
                  matchedUrl: `${ORIGIN}/dashboard/users/${USER_ID}${STATE}`,
                },
              },
              timestamp: 1,
            },
            {
              type: 5,
              data: {
                tag: "app-state",
                payload: {
                  title: "navigate",
                  stateEvent: {
                    location: {
                      HREF: `${ORIGIN}/a?q=APPSTATEQ1`,
                      lastReferrer: "https://search.example.test/r?q=REFQ9",
                      pathname: "/a",
                    },
                    visited: [{ pageUrl: `/b?x=VISITQ2` }],
                    urlCount: 2,
                  },
                },
              },
              timestamp: 2,
            },
            {
              type: 5,
              data: {
                tag: "$remote_config_received",
                payload: {
                  endpoint: "/s/",
                  urlTriggers: [{ url: "^.*/users/.*$", matching: "regex" }],
                },
              },
              timestamp: 3,
            },
            {
              type: 5,
              data: { tag: "window hidden", payload: {} },
              timestamp: 4,
            },
          ],
        },
      }),
    );

    expect(sent?.properties.$snapshot_data).toEqual([
      {
        type: 5,
        data: {
          tag: "$recording_started",
          payload: {
            reason: "url_trigger_matched",
            matchedUrl: `${ORIGIN}/dashboard/users/:id`,
          },
        },
        timestamp: 1,
      },
      {
        type: 5,
        data: {
          tag: "app-state",
          payload: {
            title: "navigate",
            stateEvent: {
              location: {
                HREF: `${ORIGIN}/a`,
                lastReferrer: "https://search.example.test",
                pathname: "/a",
              },
              visited: [{ pageUrl: "/b" }],
              urlCount: 2,
            },
          },
        },
        timestamp: 2,
      },
      {
        type: 5,
        data: {
          tag: "$remote_config_received",
          payload: {
            endpoint: "/s/",
            urlTriggers: [{ url: "", matching: "regex" }],
          },
        },
        timestamp: 3,
      },
      { type: 5, data: { tag: "window hidden", payload: {} }, timestamp: 4 },
    ]);
    expect(JSON.stringify(sent)).not.toMatch(
      /USERMAILQ7|CUSTNAME7Q|HASHMARK5|APPSTATEQ1|REFQ9|VISITQ2/,
    );
  });

  describe("exception stack frames", () => {
    const initial = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    beforeEach(() => {
      window.history.replaceState(null, "", `/dashboard/users/${USER_ID}`);
    });
    afterEach(() => {
      window.history.replaceState(null, "", initial);
    });

    const frame = (filename: string, extra: Record<string, unknown> = {}) => ({
      platform: "web:javascript",
      filename,
      function: "onclick",
      in_app: true,
      lineno: 1,
      colno: 12,
      ...extra,
    });

    it("sends a frame in an inline script by the page's origin + template and keeps script files", () => {
      const inline = `${ORIGIN}/dashboard/users/${USER_ID}?trace=FRAMEQ4${STATE}`;
      const asset = `${ORIGIN}/assets/main-abc.js?v=1`;
      const otherSite = `https://cdn.example.test/dashboard/users/${USER_ID}`;
      const sent = projectEventPageAddresses(
        event({
          event: "$exception",
          properties: {
            $exception_list: [
              {
                type: "TypeError",
                value: "x is undefined",
                mechanism: { type: "onerror", handled: false },
                stacktrace: {
                  type: "raw",
                  frames: [
                    frame(asset, { chunk_id: "c1" }),
                    frame(inline, { abs_path: inline }),
                  ],
                },
              },
              {
                type: "Error",
                value: "cause",
                stacktrace: { type: "raw", frames: [frame(otherSite)] },
              },
            ],
            $exception_level: "error",
          },
        }),
      );

      expect(sent?.properties.$exception_list).toEqual([
        {
          type: "TypeError",
          value: "x is undefined",
          mechanism: { type: "onerror", handled: false },
          stacktrace: {
            type: "raw",
            frames: [
              frame(asset, { chunk_id: "c1" }),
              frame(`${ORIGIN}/dashboard/users/:id`, {
                abs_path: `${ORIGIN}/dashboard/users/:id`,
              }),
            ],
          },
        },
        {
          type: "Error",
          value: "cause",
          stacktrace: { type: "raw", frames: [frame(otherSite)] },
        },
      ]);
      expect(JSON.stringify(sent?.properties.$exception_list)).not.toMatch(
        /FRAMEQ4|CUSTNAME7Q|HASHMARK5/,
      );
    });

    it("keeps a script file's address with its query", () => {
      const asset = `${ORIGIN}/assets/main-abc.js?v=1`;
      const sent = projectEventPageAddresses(
        event({
          event: "$exception",
          properties: {
            $exception_list: [
              { type: "Error", stacktrace: { frames: [frame(asset)] } },
            ],
          },
        }),
      );
      expect(sent?.properties.$exception_list).toEqual([
        { type: "Error", stacktrace: { frames: [frame(asset)] } },
      ]);
    });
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
