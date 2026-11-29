// Runs the real posthog-js library with the app's own PostHog set-up and
// decodes every request it sends, so the page addresses the library adds by
// itself ($current_url, $referrer, $initial_*, $session_entry_*, link hrefs,
// and the person properties sent with feature flag requests) are checked.
import { gunzipSync } from "node:zlib";
import { describe, expect, it, vi } from "vitest";

type SentRequest = { url: string; body: unknown };

const page = vi.hoisted(() => {
  vi.stubEnv("VITE_POSTHOG_KEY", "phc_synthetic_project_key");
  vi.stubEnv("VITE_POSTHOG_HOST", "https://posthog.example.test");
  vi.stubEnv("VITE_ENVIRONMENT", "production");

  const requests: SentRequest[] = [];
  // Stands in for the browser's fetch: records each request and answers it
  // with success.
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

  // Observe keeps the customer's filter and the selected graph evals in the
  // query string; the screen also has a fragment.
  const traceFilter = JSON.stringify([
    {
      column_id: "CUSTNAME7Q",
      filter_config: { filter_op: "OPERANDX9", filter_value: "PREDZ4K" },
    },
  ]);
  const graphEvals = JSON.stringify(["GRAPHEVALJ2"]);
  const query =
    `?primaryTraceFilter=${encodeURIComponent(traceFilter)}` +
    `&selectedPrimaryGraphEvals=${encodeURIComponent(graphEvals)}`;
  const path = "/dashboard/observe/synthetic-project-4e1b/llm-tracing";
  const nextPath = "/dashboard/observe/synthetic-project-4e1b/sessions";
  window.history.replaceState(null, "", `${path}${query}#frag-HASHMARK5`);

  const referrer = "https://search.example.test/results?refState=REFQ3";
  Object.defineProperty(document, "referrer", {
    configurable: true,
    get: () => referrer,
  });
  return { requests, path, nextPath, query };
});

import {
  identifyPostHogUser,
  initPostHog,
  trackPostHogEvent,
} from "../posthog";

const ORIGIN = window.location.origin;
const LINK_PATH = "/dashboard/observe/synthetic-project-4e1b/graphs";
// Text that only the screen state, the referrer's query or the link's query
// contain: none of it may reach PostHog.
const FORBIDDEN = [
  "CUSTNAME7Q",
  "OPERANDX9",
  "PREDZ4K",
  "GRAPHEVALJ2",
  "HASHMARK5",
  "REFQ3",
  "HREFQ8",
  "primaryTraceFilter",
  "selectedPrimaryGraphEvals",
  "refState",
  "linkState",
  "frag-",
];

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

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

type Decoded = { url: string; text: string; json: unknown };

const decodeRequests = (): Decoded[] =>
  page.requests.map(({ url, body }) => {
    const text = bodyText(body);
    let json: unknown;
    try {
      json = text ? JSON.parse(text) : undefined;
    } catch {
      json = undefined;
    }
    return { url, text, json };
  });

type SentEvent = {
  event: string;
  properties: Record<string, unknown>;
  $set_once?: Record<string, unknown>;
};

const eventsIn = (decoded: Decoded[]): SentEvent[] =>
  decoded
    .flatMap(({ json }) => [json].flat())
    .filter(
      (item): item is SentEvent =>
        !!item &&
        typeof item === "object" &&
        typeof (item as SentEvent).event === "string",
    );

describe("PostHog page addresses on the wire", () => {
  it("sends every page address as origin + path, with no screen state", async () => {
    initPostHog();

    // The library loads the project's config from the PostHog CDN as a
    // script; it runs here as the real script would.
    const configScript = Array.from(document.querySelectorAll("script")).find(
      (script) => script.src.includes("/config.js"),
    );
    expect(configScript).toBeDefined();
    (window as unknown as Record<string, unknown>)._POSTHOG_REMOTE_CONFIG = {
      phc_synthetic_project_key: {
        config: {
          supportedCompression: ["gzip-js", "base64"],
          autocapture_opt_out: false,
          hasFeatureFlags: true,
          sessionRecording: false,
          heatmaps: false,
        },
      },
    };
    configScript?.dispatchEvent(new Event("load"));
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

    window.history.pushState(null, "", `${page.nextPath}${page.query}`);
    await wait(50);

    window.dispatchEvent(
      new Event("onpagehide" in self ? "pagehide" : "unload"),
    );
    await wait(50);

    const decoded = decodeRequests();
    const events = eventsIn(decoded);
    const names = events.map(({ event }) => event);
    expect(names).toEqual(
      expect.arrayContaining([
        "$pageview",
        "$identify",
        "$autocapture",
        "synthetic_custom_event",
        "$pageleave",
      ]),
    );
    const flagRequests = decoded.filter(({ url }) => url.includes("/flags"));
    expect(flagRequests.length).toBeGreaterThan(0);

    // Nothing from the query strings or fragments reaches PostHog: not in
    // any request address, any request body, any script the library loads.
    const scriptUrls = Array.from(document.querySelectorAll("script")).map(
      (script) => script.src,
    );
    const sent = [
      ...decoded.map(({ url, text }) => `${url}\n${text}`),
      ...scriptUrls,
    ];
    sent.forEach((text) => {
      const twiceDecoded = decodePercent(decodePercent(text));
      FORBIDDEN.forEach((marker) => {
        expect(twiceDecoded, `request contains ${marker}`).not.toContain(
          marker,
        );
      });
    });

    const pageAddress = `${ORIGIN}${page.path}`;
    const nextAddress = `${ORIGIN}${page.nextPath}`;
    const byName = (name: string) =>
      events.filter(({ event }) => event === name);

    expect(byName("$pageview")[0].properties.$current_url).toBe(pageAddress);
    expect(byName("$pageview").at(-1)?.properties.$current_url).toBe(
      nextAddress,
    );
    expect(byName("synthetic_custom_event")[0].properties).toMatchObject({
      $current_url: pageAddress,
      $pathname: page.path,
      $referrer: "https://search.example.test/results",
      plan: "team",
    });
    expect(byName("$pageleave")[0].properties.$current_url).toBe(nextAddress);
    events.forEach(({ properties }) => {
      expect([pageAddress, nextAddress]).toContain(properties.$current_url);
    });

    const click = byName("$autocapture")[0].properties;
    expect(click.$elements_chain).toContain(`attr__href="${LINK_PATH}"`);

    expect(byName("$identify")[0].$set_once).toMatchObject({
      $initial_current_url: pageAddress,
      $initial_referrer: "https://search.example.test/results",
    });

    const flagPerson = (
      flagRequests.at(-1)?.json as { person_properties?: unknown }
    )?.person_properties;
    expect(flagPerson).toMatchObject({
      $initial_current_url: pageAddress,
      $initial_referrer: "https://search.example.test/results",
    });
  });
});
