// Shared helpers for the PostHog wire tests: they decode the requests the
// real posthog-js library sends through a recording transport, and check that
// no screen state reaches PostHog.
import { gunzipSync } from "node:zlib";
import type { CaptureResult, PostHog } from "posthog-js";
import type { RouteObject } from "react-router-dom";
import { expect } from "vitest";

export type SentRequest = { url: string; body: unknown };
export type Decoded = { url: string; text: string; json: unknown };
export type SentEvent = {
  event: string;
  uuid?: string;
  properties: Record<string, unknown>;
  $set_once?: Record<string, unknown>;
};

export const PROJECT_TOKEN = "phc_synthetic_project_key";
export const ORIGIN = window.location.origin;

// The shape of the app's route tree for the pages these tests visit
// (src/routes/sections/dashboard.jsx), with the app's 404 catch-all.
export const WIRE_ROUTES: RouteObject[] = [
  {
    path: "/dashboard",
    children: [
      { path: "users/:userId" },
      { path: "observe/:observeId/trace/:traceId" },
      {
        path: "observe/:observeId",
        children: [
          { path: "llm-tracing" },
          { path: "sessions" },
          { path: "graphs" },
        ],
      },
    ],
  },
  { path: "/shared/:token" },
  { path: "*" },
];

// Text that only screen state, path values, the referrer's query or a link's
// query contain: none of it may reach PostHog.
export const FORBIDDEN = [
  "CUSTNAME7Q",
  "OPERANDX9",
  "PREDZ4K",
  "GRAPHEVALJ2",
  "HASHMARK5",
  "REFQ3",
  "HREFQ8",
  "PROJM3",
  "USERMAILQ7",
  "USERTABQ2",
  "TRACEIDM4",
  "primaryTraceFilter",
  "selectedPrimaryGraphEvals",
  "refState",
  "linkState",
  "frag-",
  "REFPATHK6",
  // The query of a link whose address cannot be parsed, and the first
  // segment of a "//" path (a host would be sent in lower case).
  "TOKMARK7",
  "hostmark8",
  // The queries, user info and path values of links written in unusual ways
  // (trailing backslash, backslashes for slashes, "scheme:path", a leading
  // space, a chain cut short).
  "BSTRAILQ1",
  "ESCQUOTEQ2",
  "PLAINQUOTEQ3",
  "LEADSPACEQ4",
  "NULLEADQ5",
  "SPSLASHQ6",
  "BSBSQ7",
  "BSSLASHQ8",
  "SLASHBSQ9",
  "SAMEORIGINQ10",
  "SAMEORIGINQ11",
  "userdash123",
  "userslash123",
  "XLINKQ12",
  "USERINFOQ13",
  "PASSWORDQ13",
  "QUERYQ13",
  "IDNQ14",
  "MAILQ15",
  "CUTQ16",
  "bücher",
  // A console message, which the library's logs extension would send.
  "CONSOLEWARNQ18",
];

// An external referrer: only its origin may be sent.
export const REFERRER = "https://search.example.test/REFPATHK6?refState=REFQ3";
export const REFERRER_ORIGIN = "https://search.example.test";

export const wait = (ms: number) =>
  new Promise((resolve) => setTimeout(resolve, ms));

const decodePercent = (text: string): string => {
  try {
    return decodeURIComponent(text);
  } catch {
    return text.replace(/%[0-9a-f]{2}/gi, (sequence) => {
      try {
        return decodeURIComponent(sequence);
      } catch {
        return sequence;
      }
    });
  }
};

const bodyText = (body: unknown): string => {
  if (body === undefined || body === null) return "";
  if (typeof body === "string") {
    if (!body.startsWith("data=")) return body;
    const base64 = decodeURIComponent(body.slice("data=".length));
    return Buffer.from(base64, "base64").toString("utf8");
  }
  const bytes = Buffer.from(body as ArrayBuffer);
  // gzip starts with 1f 8b.
  return bytes[0] === 0x1f && bytes[1] === 0x8b
    ? gunzipSync(bytes).toString("utf8")
    : bytes.toString("utf8");
};

export const decodeRequests = (requests: SentRequest[]): Decoded[] =>
  requests.map(({ url, body }) => {
    const text = bodyText(body);
    let json: unknown;
    try {
      json = text ? JSON.parse(text) : undefined;
    } catch {
      json = undefined;
    }
    return { url, text, json };
  });

export const isFlagsRequest = ({ url }: Decoded) => url.includes("/flags");

export const eventsIn = (decoded: Decoded[]): SentEvent[] =>
  decoded
    .flatMap(({ json }) => [json].flat())
    .filter(
      (item): item is SentEvent =>
        !!item &&
        typeof item === "object" &&
        typeof (item as SentEvent).event === "string",
    );

const pathOf = (url: string) => {
  try {
    return new URL(url).pathname;
  } catch {
    return url;
  }
};

/**
 * Fails when any request address, body or loaded script holds a marker, and
 * lists every marker found with where it was sent ("USERMAILQ7 in /e/
 * $pageview").
 */
export const expectNoMarkers = (decoded: Decoded[]) => {
  const sent: [label: string, text: string][] = [];
  decoded.forEach(({ url, text, json }) => {
    const path = pathOf(url);
    sent.push([`${path} address`, url]);
    const events = eventsIn([{ url, text, json }]);
    if (events.length) {
      events.forEach((item) => {
        sent.push([`${path} ${item.event}`, JSON.stringify(item)]);
      });
    } else {
      sent.push([`${path} body`, text]);
    }
  });
  document.querySelectorAll("script").forEach((script) => {
    sent.push(["script address", script.src]);
  });
  const found = new Set<string>();
  sent.forEach(([label, text]) => {
    const twiceDecoded = decodePercent(decodePercent(text));
    FORBIDDEN.forEach((marker) => {
      if (twiceDecoded.includes(marker)) found.add(`${marker} in ${label}`);
    });
  });
  expect([...found], "markers sent to PostHog").toEqual([]);
};

/**
 * The library loads the project's config from the PostHog CDN as a script;
 * it runs here as the real script would. `extra` adds settings to the
 * project's config (for example the logs extension's).
 */
export const loadRemoteConfig = (extra: Record<string, unknown> = {}) => {
  const configScript = Array.from(document.querySelectorAll("script")).find(
    (script) => script.src.includes("/config.js"),
  );
  expect(configScript).toBeDefined();
  (window as unknown as Record<string, unknown>)._POSTHOG_REMOTE_CONFIG = {
    [PROJECT_TOKEN]: {
      config: {
        supportedCompression: ["gzip-js", "base64"],
        autocapture_opt_out: false,
        hasFeatureFlags: true,
        sessionRecording: false,
        heatmaps: false,
        ...extra,
      },
    },
  };
  configScript?.dispatchEvent(new Event("load"));
};

/**
 * Records each event as the library built it, before the app's before_send
 * hook changes it.
 */
export const recordEventsBeforeHook = (ph: PostHog): CaptureResult[] => {
  const seen: CaptureResult[] = [];
  const existing = ph.config.before_send;
  const hooks = Array.isArray(existing) ? existing : existing ? [existing] : [];
  ph.config.before_send = [
    (event) => {
      if (event) seen.push(structuredClone(event));
      return event;
    },
    ...hooks,
  ];
  return seen;
};

/** The name of the library's cookie and localStorage entry. */
export const persistenceKey = `ph_${PROJECT_TOKEN}_posthog`;
