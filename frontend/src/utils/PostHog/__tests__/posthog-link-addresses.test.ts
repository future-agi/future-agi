// The real posthog-js library, with the app's own PostHog set-up, given links
// whose addresses are written in ways a URL parser reads differently from a
// plain "scheme://host/path": a trailing backslash, quotes, leading spaces and
// control characters, backslashes for slashes, "scheme:path" forms, user info,
// a non-ASCII host and a chain cut short by the library's own length limit.
// The library builds $elements_chain itself, so the chains projected here are
// the real ones. No query, user info or path of those links may reach PostHog.
import { describe, expect, it, vi } from "vitest";
import { projectEventPageAddresses } from "src/utils/posthog-page-address";
import {
  WIRE_ROUTES,
  decodeRequests,
  eventsIn,
  expectNoMarkers,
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

import { initPostHog, posthog } from "../posthog";

// Where the link is reported: the chain keeps a link's address in
// attr__href and in href; "a:" is the link's own element.
const both = (link: string) =>
  `a:attr__href="${link}"href="${link}"nth-child="`;

type LinkCase = {
  name: string;
  // The attribute holding the address, and its value.
  attribute?: string;
  value: string;
  // The address in $elements (each attribute is projected on its own).
  elements: string;
  // The start of the projected chain; "whole" when nothing may follow it.
  chain: string;
  whole?: boolean;
};

const LINKS: LinkCase[] = [
  {
    name: "a trailing backslash, which swallows the next attribute",
    value: "https://h1.example.test/p?t=BSTRAILQ1\\",
    elements: "https://h1.example.test",
    chain: 'a:attr__href=""',
    whole: true,
  },
  {
    name: "a backslash before a quote, inside the address",
    value: 'https://h2.example.test/p?a=\\"&t=ESCQUOTEQ2',
    elements: "https://h2.example.test",
    chain: both("https://h2.example.test"),
  },
  {
    name: "a quote inside the address",
    value: 'https://h3.example.test/p?a="&t=PLAINQUOTEQ3',
    elements: "https://h3.example.test",
    chain: both("https://h3.example.test"),
  },
  {
    name: "a leading space and a port that is not valid",
    value: " https://h4.example.test:99999/?t=LEADSPACEQ4",
    elements: "",
    chain: both(""),
  },
  {
    name: "a leading control character and an unclosed IPv6 host",
    value: "\u0000https://[::1/?t=NULLEADQ5",
    elements: "",
    chain: both(""),
  },
  {
    name: "a leading space before //",
    value: " //h6.example.test/a?t=SPSLASHQ6",
    elements: "//h6.example.test",
    chain: both("//h6.example.test"),
  },
  {
    name: "two backslashes for the slashes",
    value: "\\\\h7.example.test/a?t=BSBSQ7",
    elements: "//h7.example.test",
    chain: both("//h7.example.test"),
  },
  {
    name: "a backslash and a slash",
    value: "\\/h8.example.test/a?t=BSSLASHQ8",
    elements: "//h8.example.test",
    chain: both("//h8.example.test"),
  },
  {
    name: "a slash and a backslash",
    value: "/\\h9.example.test/a?t=SLASHBSQ9",
    elements: "//h9.example.test",
    chain: both("//h9.example.test"),
  },
  {
    name: "a scheme and a path without slashes, on this page's scheme",
    value: "http:userdash123/profile?t=SAMEORIGINQ10",
    elements: "/:id",
    chain: both("/:id"),
  },
  {
    name: "a scheme and one slash, on this page's scheme",
    value: "http:/userslash123/x?t=SAMEORIGINQ11",
    elements: "/:id",
    chain: both("/:id"),
  },
  {
    name: "xlink:href",
    attribute: "xlink:href",
    value: "https://h12.example.test/p?t=XLINKQ12",
    elements: "https://h12.example.test",
    chain: 'a:attr__xlink:href="https://h12.example.test"nth-child="',
  },
  {
    name: "user info before the host",
    value: "https://USERINFOQ13:PASSWORDQ13@h13.example.test/p?t=QUERYQ13",
    elements: "https://h13.example.test",
    chain: both("https://h13.example.test"),
  },
  {
    name: "a non-ASCII host",
    value: "https://bücher.example.test/p?t=IDNQ14",
    elements: "https://xn--bcher-kva.example.test",
    chain: both("https://xn--bcher-kva.example.test"),
  },
  {
    name: "a mailto link",
    value: "mailto:cust@example.test?subject=MAILQ15",
    elements: "mailto:",
    chain: both("mailto:"),
  },
];

const click = (link: HTMLElement) => {
  link.addEventListener("click", (event) => event.preventDefault());
  document.body.appendChild(link);
  link.dispatchEvent(
    new MouseEvent("click", { bubbles: true, cancelable: true }),
  );
};

const anchor = (attribute: string, value: string) => {
  const link = document.createElement("a");
  link.setAttribute(attribute, value);
  link.textContent = "Open";
  return link;
};

// The library cuts every string at 65535 characters before it sends the
// event. A link with many long attributes (all listed before attr__href)
// puts the cut inside the address, after the part that holds the query.
const CUT_AT = 50;
const CUT_HREF = "https://h16.example.test/p?t=CUTQ16-" + "z".repeat(100);
const longLink = () => {
  const link = anchor("href", CUT_HREF);
  const names = Array.from(
    { length: 65 },
    (_, i) => `data-aaa-${String(i).padStart(2, "0")}`,
  );
  // "attr__<name>=" + quote + value + quote for each attribute, "a:" before
  // them and 'attr__href="' just before the address.
  const fixed = 2 + 12;
  const used = names.reduce((sum, name) => sum + 6 + name.length + 3, 0);
  const total = 65535 - CUT_AT - fixed - used;
  names.forEach((name, i) => {
    const length =
      i < names.length - 1 ? 1000 : total - 1000 * (names.length - 1);
    link.setAttribute(name, "x".repeat(length));
  });
  return link;
};

describe("PostHog link addresses written in unusual ways", () => {
  it("sends only an origin, a template or a scheme for each of them", async () => {
    window.history.replaceState(null, "", "/dashboard/users/synthetic-user");

    initPostHog({ routes: WIRE_ROUTES });
    const beforeHook = recordEventsBeforeHook(posthog);
    loadRemoteConfig();
    await wait(50);

    LINKS.forEach(({ attribute = "href", value }) => {
      click(anchor(attribute, value));
    });
    click(longLink());
    await wait(50);
    window.dispatchEvent(
      new Event("onpagehide" in self ? "pagehide" : "unload"),
    );
    await wait(50);

    const built = beforeHook.filter(({ event }) => event === "$autocapture");
    const decoded = decodeRequests(transport.requests);
    const sent = eventsIn(decoded).filter(
      ({ event }) => event === "$autocapture",
    );
    expect(built).toHaveLength(LINKS.length + 1);
    expect(sent).toHaveLength(LINKS.length + 1);

    LINKS.forEach(
      ({ name, attribute = "href", value, elements, chain, whole }, i) => {
        const key = `attr__${attribute}`;
        // The library wrote the address into the chain as it was found.
        const marker = /[A-Z]{3,}Q\d+/.exec(value)?.[0] ?? "";
        expect(marker, name).not.toBe("");
        expect(String(built[i].properties.$elements_chain), name).toContain(
          marker,
        );
        const projected = sent[i].properties;
        const [first] = projected.$elements as Record<string, unknown>[];
        expect(first[key], name).toBe(elements);
        const projectedChain = String(projected.$elements_chain);
        expect(
          projectedChain.startsWith(chain),
          `${name}: ${projectedChain}`,
        ).toBe(true);
        if (whole) expect(projectedChain, name).toBe(chain);
      },
    );

    // The chain was cut inside the address, with no closing quote.
    const cut = String(built[LINKS.length].properties.$elements_chain);
    expect(cut).toHaveLength(65535);
    expect(cut).toMatch(/attr__href="[^"]*$/);
    expect(cut).toContain("CUTQ16");
    const cutSent = String(sent[LINKS.length].properties.$elements_chain);
    expect(cutSent.endsWith('attr__href=""')).toBe(true);
    expect(cutSent).not.toContain("CUTQ16");

    expectNoMarkers(decoded);
  });

  it("sends no query for any part of a chain cut short at any length", async () => {
    // A chain as the library writes it for a link with a quote and a
    // backslash in its address and a second link above it.
    const chain =
      'a:attr__href="https://h17.example.test/p?a=\\"&t=PREFIXQ17\\"href="https://h17.example.test/p?a=\\"&t=PREFIXQ17\\"nth-child="1"text="Open";' +
      'a:attr__href="/dashboard/users/PREFIXQ17?x=PREFIXQ17"nth-child="2";body:nth-child="1"';
    for (let length = 0; length <= chain.length; length += 1) {
      const sent = projectEventPageAddresses({
        uuid: "synthetic-uuid",
        event: "$autocapture",
        properties: { $elements_chain: chain.slice(0, length) },
      });
      expect(
        String(sent?.properties.$elements_chain),
        `cut at ${length}`,
      ).not.toContain("PREFIXQ17");
    }
  });
});
