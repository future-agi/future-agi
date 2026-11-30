// Generated addresses, links and garbage text, run through every place the
// PostHog hook projects a page address or a link. The generator uses a fixed
// seed, so every run checks the same inputs; a failure lists the input, where
// it went and what was sent.
//
// Each projected value must be exactly one of:
//   ""                                    nothing
//   "$direct"                             only for input that reads as "$direct"
//   "mailto:", "tel:", ...                a bare allowlisted scheme (links only)
//   "https://host[:port]", "//host[:port]" an origin (the host as the URL
//                                         parser writes it: lower case, ASCII)
//   [origin] + "/template"                route segments, ":id" placeholders, or
//                                         one of the one-time-code patterns
// and no generated marker may be sent anywhere. Markers are upper case: the
// parser writes a host in lower case, so a marker the parser itself reads as
// a host (text before an inserted "?" in user info) is sent only as that
// host, which the origin rule allows.
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import type { CaptureResult, Properties } from "posthog-js";
import type { RouteObject } from "react-router-dom";
import { setAnalyticsRoutes } from "../analyticsRouteRegistry";
import {
  projectEventPageAddresses,
  projectFlagPersonAddresses,
  projectLinkAddress,
  projectPageAddress,
  projectPathnameValue,
} from "../posthog-page-address";

const SEED = 0x5eed2026;
const COUNT = 400;

// mulberry32: a small deterministic generator, so no dependency is needed.
const generator = (seed: number) => {
  let state = seed >>> 0;
  return () => {
    state = (state + 0x6d2b79f5) >>> 0;
    let t = state;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
};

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
  { path: "/graphs" },
  { path: "/a" },
  { path: "*" },
];
const ROUTE_SEGMENTS = [
  "dashboard",
  "develop",
  "users",
  "observe",
  "trace",
  "llm-tracing",
  "graphs",
  "a",
  ":id",
];
// The analyticsUrl patterns of paths that carry a one-time code.
const ONE_TIME_CODE_TEMPLATES = [
  "/auth/jwt/invitation/accept/:uuid/:token",
  "/auth/jwt/invitation/set-password/:uuid/:token",
  "/auth/jwt/verify/:uuid/:token",
  "/shared/:token",
];
// Written in two parts: a script URL as one text trips the no-script-url rule.
const SCRIPT_SCHEME = "java" + "script:";
const LINK_SCHEMES = [
  "mailto:",
  "tel:",
  "sms:",
  SCRIPT_SCHEME,
  "data:",
  "blob:",
  "about:",
  "file:",
  "ftp:",
  "ws:",
  "wss:",
];

const escapeRegExp = (text: string) =>
  text.replace(/[.*+?^${}()|[\]\\-]/g, "\\$&");
const SEGMENT = `(?:${ROUTE_SEGMENTS.map(escapeRegExp).join("|")})`;
const TEMPLATE = new RegExp(`^(?:/|(?:/${SEGMENT})+)$`);
// A host as the URL parser writes it: printable ASCII without upper case and
// without the code points a host cannot hold, or an IPv6 address.
const HOST = String.raw`(?:\[[0-9a-f:.]+\]|[a-z0-9!"$&'()*+,\-.;=_\x60{}~]+)`;
const ORIGIN_FORM = new RegExp(`^(?:https?:)?//${HOST}(?::\\d{1,5})?`);

const isTemplate = (path: string) =>
  TEMPLATE.test(path) || ONE_TIME_CODE_TEMPLATES.includes(path);

const isOriginAndTemplate = (value: string) => {
  const origin = ORIGIN_FORM.exec(value);
  if (!origin) return isTemplate(value);
  const rest = value.slice(origin[0].length);
  return rest === "" || isTemplate(rest);
};

// The URL parser's reading of the text (see normaliseAddress): leading and
// trailing C0 controls and spaces ignored, tabs and line breaks removed.
const normalised = (text: string) => {
  let start = 0;
  let end = text.length;
  while (start < end && text.charCodeAt(start) <= 0x20) start += 1;
  while (end > start && text.charCodeAt(end - 1) <= 0x20) end -= 1;
  return text.slice(start, end).replace(/[\t\n\r]/g, "");
};

type Kind = "page" | "pathname" | "link";

const allowed = (kind: Kind, input: string, output: unknown): boolean => {
  if (typeof output !== "string") return false;
  if (output === "") return true;
  if (kind === "pathname") return isTemplate(output);
  if (kind === "page" && output === "$direct") {
    return normalised(input) === "$direct";
  }
  if (kind === "link" && LINK_SCHEMES.includes(output)) return true;
  return isOriginAndTemplate(output);
};

// --- generator -----------------------------------------------------------

const MARKER = (index: number) => `QM${index}X`;

const SCHEMES = [
  "https:",
  "http:",
  "HTTPS:",
  "HtTp:",
  "",
  "mailto:",
  "MAILTO:",
  "tel:",
  SCRIPT_SCHEME,
  "data:",
  "ftp:",
  "ws:",
  "file:",
  "blob:",
  "trace-7f3a9:",
  "user.123:",
  "x:",
  "c:",
  "chrome-extension:",
];
const SEPARATORS = ["//", "/", "", "\\\\", "/\\", "\\/", "///", " //"];
const USER_INFO = (m: string) => [
  "",
  "",
  "user:pass@",
  `${m}:pw@`,
  `u:${m}@`,
  "@",
  ":@",
];
const HOSTS = [
  "h.example.test",
  "BÜCHER.example.test",
  "bücher.example.test",
  "xn--bcher-kva.example.test",
  "例え.テスト",
  "שלום.example.test",
  "مثال.example.test",
  "[::1]",
  "[2001:db8::1]",
  "[::1",
  "127.0.0.1",
  "0x7f.1",
  "localhost",
  window.location.host,
  "",
  "h%41.example.test",
  "h..example.test",
];
const PORTS = ["", "", ":443", ":80", ":3000", ":99999", ":", ":abc"];
const PATHS = (m: string) => [
  "",
  "/",
  `/dashboard/users/${m}`,
  `/dashboard/observe/${m}/trace/${m}`,
  "/graphs",
  `/${m}`,
  `//${m}`,
  `/%2e%2e/${m}`,
  `/dashboard/users/%${m}`,
  `/\u202e${m}`,
  `/ü/${m}`,
  `/shared/${m}`,
  `/a/${m};x=1`,
];
const QUERIES = (m: string) => [
  "",
  "",
  `?${m}`,
  `?q=${m}&x=1`,
  "?",
  `?next=https://h.example.test/${m}`,
];
const FRAGMENTS = (m: string) => [
  "",
  "",
  `#${m}`,
  `#/dashboard/users/${m}`,
  "#",
];
const RELATIVE = (m: string) => [
  `?${m}`,
  `#${m}`,
  m,
  `./${m}`,
  `../${m}`,
  `dashboard/users/${m}`,
  `trace-7f3a9:span/${m}`,
  `user.123:edit?${m}`,
  `http:${m}/x`,
  `https:${m}/x`,
  `https:/${m}/x`,
  `${m}:${m}`,
];
const DIRECT = (m: string) => [
  "$direct",
  " $direct",
  "$direct\t",
  "$DIRECT",
  `$direct?${m}`,
];
const GARBAGE = [
  "\u0000",
  "\u0001",
  "\u001f",
  "\t",
  "\n",
  "\r",
  " ",
  "\\",
  '"',
  "'",
  "%",
  "%00",
  "%2F",
  "%5C",
  "@",
  ":",
  "/",
  "?",
  "#",
  "\u00a0",
  "\u202e",
  "\u200b",
  "\ufeff",
  "\ud800",
  "😀",
  "=",
  ";",
  "&",
  "[",
  "]",
];

const generate = (random: () => number, index: number): string => {
  const pick = (items: string[]): string =>
    items[Math.floor(random() * items.length)];
  const m = MARKER(index);
  const family = random();
  let text: string;
  if (family < 0.6) {
    text =
      pick(SCHEMES) +
      pick(SEPARATORS) +
      pick(USER_INFO(m)) +
      pick(HOSTS) +
      pick(PORTS) +
      pick(PATHS(m)) +
      pick(QUERIES(m)) +
      pick(FRAGMENTS(m));
  } else if (family < 0.75) {
    text = pick(PATHS(m)) + pick(QUERIES(m)) + pick(FRAGMENTS(m));
  } else if (family < 0.92) {
    text = pick(RELATIVE(m));
  } else {
    text = pick(DIRECT(m));
  }
  // Odd case for the scheme.
  if (random() < 0.2) {
    text = text.replace(/^[a-z]+:/i, (scheme) =>
      Array.from(scheme, (c) =>
        random() < 0.5 ? c.toUpperCase() : c.toLowerCase(),
      ).join(""),
    );
  }
  // Garbage inserted at random places.
  const insertions = Math.floor(random() * 4);
  for (let i = 0; i < insertions; i += 1) {
    const at = Math.floor(random() * (text.length + 1));
    text = text.slice(0, at) + pick(GARBAGE) + text.slice(at);
  }
  // Cut short at a random length.
  if (random() < 0.25)
    text = text.slice(0, Math.floor(random() * (text.length + 1)));
  return text;
};

// --- where the inputs go -------------------------------------------------

const PAGE_KEYS = [
  "$current_url",
  "$referrer",
  "$session_entry_url",
  "$session_entry_referrer",
  "$initial_current_url",
  "$initial_referrer",
  "$external_click_url",
];
const PATHNAME_KEYS = [
  "$pathname",
  "$prev_pageview_pathname",
  "$initial_pathname",
  "$session_entry_pathname",
];
const LINK_KEYS = ["href", "attr__href", "attr__xlink:href"];

// $elements_chain as the library writes it (autocapture-utils.ts
// escapeQuotes: a quote, or a backslash and a quote, becomes \").
const chainValue = (text: string) => text.replace(/"|\\"/g, '\\"');
const chainFor = (href: string) =>
  `a:attr__href="${chainValue(href)}"href="${chainValue(href.slice(0, 2048))}"nth-child="1"nth-of-type="1"text="Go";` +
  `svg:attr__xlink:href="${chainValue(href)}"nth-child="2";div.row:nth-child="3"`;

// The link values in a projected chain: each value after href=" up to the
// quote that ends it (a projected value holds a quote only as \").
const chainLinks = (chain: string): string[] => {
  const links: string[] = [];
  const opening = /href="/gi;
  let match = opening.exec(chain);
  while (match) {
    let end = match.index + match[0].length;
    while (
      end < chain.length &&
      !(chain[end] === '"' && chain[end - 1] !== "\\")
    )
      end += 1;
    links.push(
      chain.slice(match.index + match[0].length, end).replace(/\\"/g, '"'),
    );
    match = opening.exec(chain);
  }
  return links;
};

type Output = { place: string; kind: Kind; value: unknown };

const outputsFor = (
  input: string,
  index: number,
  random: () => number,
): { outputs: Output[]; sent: unknown[] } => {
  const outputs: Output[] = [];
  const sent: unknown[] = [];
  const add = (place: string, kind: Kind, value: unknown) => {
    outputs.push({ place, kind, value });
    sent.push(value);
  };

  add("projectPageAddress", "page", projectPageAddress(input));
  add("projectPathnameValue", "pathname", projectPathnameValue(input));
  add("projectLinkAddress", "link", projectLinkAddress(input));

  const addresses: Properties = {};
  PAGE_KEYS.forEach((key) => {
    addresses[key] = input;
  });
  PATHNAME_KEYS.forEach((key) => {
    addresses[key] = input;
  });
  LINK_KEYS.forEach((key) => {
    addresses[key] = input;
  });
  const chain = chainFor(input);
  const cut = chain.slice(0, Math.floor(random() * (chain.length + 1)));
  const event: CaptureResult = {
    uuid: "synthetic-uuid",
    event: "$autocapture",
    properties: {
      ...addresses,
      $elements: [
        {
          tag_name: "a",
          attr__href: input,
          href: input,
          "attr__xlink:href": input,
        },
      ],
      $elements_chain: chain,
      $heatmap_data: { [input]: [{ x: 1, y: 1 }] },
    },
    $set: { ...addresses },
    $set_once: { ...addresses },
  };
  const projected = projectEventPageAddresses(event);
  sent.push(projected);
  const kindOf = (key: string): Kind =>
    PATHNAME_KEYS.includes(key)
      ? "pathname"
      : LINK_KEYS.includes(key)
        ? "link"
        : "page";
  (["properties", "$set", "$set_once"] as const).forEach((part) => {
    const values = (projected?.[part] ?? {}) as Properties;
    Object.keys(addresses).forEach((key) => {
      outputs.push({
        place: `${part}.${key}`,
        kind: kindOf(key),
        value: values[key],
      });
    });
  });
  const [element] = (projected?.properties.$elements ?? []) as Properties[];
  LINK_KEYS.forEach((key) => {
    outputs.push({
      place: `$elements[0].${key}`,
      kind: "link",
      value: element?.[key],
    });
  });
  chainLinks(String(projected?.properties.$elements_chain)).forEach(
    (link, i) => {
      outputs.push({
        place: `$elements_chain link ${i}`,
        kind: "link",
        value: link,
      });
    },
  );
  Object.keys(
    (projected?.properties.$heatmap_data ?? {}) as Properties,
  ).forEach((key) => {
    outputs.push({ place: "$heatmap_data key", kind: "page", value: key });
  });

  const cutProjected = projectEventPageAddresses({
    uuid: "synthetic-uuid",
    event: "$autocapture",
    properties: { $elements_chain: cut },
  });
  sent.push(cutProjected);
  chainLinks(String(cutProjected?.properties.$elements_chain)).forEach(
    (link, i) => {
      outputs.push({
        place: `cut $elements_chain link ${i}`,
        kind: "link",
        value: link,
      });
    },
  );

  const replay = projectEventPageAddresses({
    uuid: "synthetic-uuid",
    event: "$snapshot",
    properties: {
      $snapshot_data: [
        { type: 4, data: { href: input, width: 1, height: 1 }, timestamp: 1 },
        {
          type: 5,
          data: { tag: "$pageview", payload: { href: input } },
          timestamp: 2,
        },
        {
          type: 5,
          data: { tag: "$url_changed", payload: { href: input } },
          timestamp: 3,
        },
        {
          type: 6,
          data: {
            plugin: "rrweb/network@1",
            payload: {
              requests: [
                { name: input, entryType: "navigation", startTime: 0 },
                { name: input, initiatorType: "navigation", startTime: 0 },
              ],
            },
          },
          timestamp: 4,
        },
        {
          type: 5,
          data: {
            tag: "$recording_started",
            payload: { reason: "url_trigger_matched", matchedUrl: input },
          },
          timestamp: 5,
        },
      ],
    },
  });
  sent.push(replay);
  const records = (replay?.properties.$snapshot_data ?? []) as {
    data: {
      href?: unknown;
      payload?: {
        href?: unknown;
        matchedUrl?: unknown;
        requests?: { name: unknown }[];
      };
    };
  }[];
  outputs.push({
    place: "replay Meta href",
    kind: "page",
    value: records[0]?.data.href,
  });
  outputs.push({
    place: "replay $pageview href",
    kind: "page",
    value: records[1]?.data.payload?.href,
  });
  outputs.push({
    place: "replay $url_changed href",
    kind: "page",
    value: records[2]?.data.payload?.href,
  });
  (records[3]?.data.payload?.requests ?? []).forEach(({ name }, i) => {
    outputs.push({
      place: `replay navigation name ${i}`,
      kind: "page",
      value: name,
    });
  });
  outputs.push({
    place: "replay $recording_started matchedUrl",
    kind: "page",
    value: records[4]?.data.payload?.matchedUrl,
  });

  // Stack frames in an inline script name this document, with whatever query
  // and fragment it has. The query and fragment are taken from the index and
  // the input, so the generator's sequence is the same as without them.
  const m = MARKER(index);
  const documentAddress = `${window.location.origin}${window.location.pathname}`;
  const queries = QUERIES(m);
  const fragments = FRAGMENTS(m);
  const frameAddresses = [
    `${documentAddress}${queries[index % queries.length]}${fragments[index % fragments.length]}`,
    `${documentAddress}?${input}`,
    `${documentAddress}#${input}`,
  ];
  const exception = projectEventPageAddresses({
    uuid: "synthetic-uuid",
    event: "$exception",
    properties: {
      $exception_list: [
        {
          type: "Error",
          value: "synthetic",
          stacktrace: {
            type: "raw",
            frames: frameAddresses.map((address) => ({
              platform: "web:javascript",
              filename: address,
              abs_path: address,
              function: "?",
              in_app: true,
              lineno: 1,
              colno: 1,
            })),
          },
        },
      ],
    },
  });
  sent.push(exception);
  const [projectedException] = (exception?.properties.$exception_list ??
    []) as { stacktrace?: { frames?: Properties[] } }[];
  frameAddresses.forEach((_, i) => {
    const projectedFrame = projectedException?.stacktrace?.frames?.[i];
    outputs.push({
      place: `exception frame ${i} filename`,
      kind: "page",
      value: projectedFrame?.filename,
    });
    outputs.push({
      place: `exception frame ${i} abs_path`,
      kind: "page",
      value: projectedFrame?.abs_path,
    });
  });

  const flagProperties: Properties[] = [];
  projectFlagPersonAddresses({
    get_property: (key: string) => {
      if (key === "$initial_person_info") return { r: input, u: input };
      if (key === "$initial_referrer_info") return { $referrer: input };
      return undefined;
    },
    setPersonPropertiesForFlags: (properties: Properties) => {
      flagProperties.push(properties);
    },
  } as unknown as Parameters<typeof projectFlagPersonAddresses>[0]);
  sent.push(flagProperties);
  flagProperties.forEach((properties) => {
    Object.entries(properties).forEach(([key, value]) => {
      outputs.push({
        place: `flag person property ${key}`,
        kind: key === "$initial_pathname" ? "pathname" : "page",
        value,
      });
    });
  });

  return { outputs, sent };
};

describe("PostHog address projection, generated inputs", () => {
  let unregister: () => void;
  beforeAll(() => {
    window.history.replaceState(null, "", "/dashboard/users/synthetic-user");
    unregister = setAnalyticsRoutes(ROUTES);
  });
  afterAll(() => {
    unregister();
    window.history.replaceState(null, "", "/");
  });

  it(`sends only "", "$direct", an allowed scheme, an origin or a template, and no marker (seed 0x${SEED.toString(16)}, ${COUNT} inputs)`, () => {
    const random = generator(SEED);
    const failures: string[] = [];
    let checked = 0;
    for (let index = 0; index < COUNT; index += 1) {
      const input = generate(random, index);
      const marker = MARKER(index);
      const { outputs, sent } = outputsFor(input, index, random);
      for (const { place, kind, value } of outputs) {
        checked += 1;
        if (!allowed(kind, input, value)) {
          failures.push(
            `${JSON.stringify(input)} ${place} -> ${JSON.stringify(value)}`,
          );
        }
      }
      const text = JSON.stringify(sent);
      if (text.includes(marker)) {
        failures.push(
          `${JSON.stringify(input)}: ${marker} sent in ${text.slice(0, 400)}`,
        );
      }
    }
    expect(
      failures.slice(0, 25),
      `${failures.length} of ${checked} outputs`,
    ).toEqual([]);
    // Every input reached every place.
    expect(checked).toBeGreaterThan(COUNT * 40);
  });

  it("generates the same inputs for the same seed", () => {
    const first = generator(SEED);
    const second = generator(SEED);
    const a = Array.from({ length: 20 }, (_, i) => generate(first, i));
    const b = Array.from({ length: 20 }, (_, i) => generate(second, i));
    expect(a).toEqual(b);
    expect(new Set(a).size).toBeGreaterThan(10);
  });
});
