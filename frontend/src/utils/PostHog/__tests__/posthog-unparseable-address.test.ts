// The real posthog-js library, with the app's own PostHog set-up, given
// addresses that do not parse as written: a link whose http(s) address
// cannot be parsed, and a page whose path starts with "//". Neither the
// link's query nor the path's first segment may reach PostHog.
import { describe, expect, it, vi } from "vitest";
import {
  ORIGIN,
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

// new URL() rejects it: the port is not a number.
const UNPARSEABLE_LINK = "https://host:port/reset?token=TOKMARK7";
// A path on this origin that starts with "//": read as an address, its first
// segment would be a host.
const DOUBLE_SLASH_PATH = "//hostmark8/dashboard/users/x";

describe("PostHog addresses that do not parse as written", () => {
  it("sends nothing of an unparseable link and no host from a // path", async () => {
    window.history.replaceState(null, "", "/dashboard/users/synthetic-user");

    initPostHog({ routes: WIRE_ROUTES });
    const beforeHook = recordEventsBeforeHook(posthog);
    loadRemoteConfig();
    await wait(50);

    const link = document.createElement("a");
    link.setAttribute("href", UNPARSEABLE_LINK);
    link.textContent = "Reset password";
    link.addEventListener("click", (event) => event.preventDefault());
    document.body.appendChild(link);
    link.dispatchEvent(
      new MouseEvent("click", { bubbles: true, cancelable: true }),
    );

    window.history.pushState(null, "", `${ORIGIN}${DOUBLE_SLASH_PATH}`);
    await wait(50);
    window.history.pushState(null, "", "/dashboard/users/synthetic-user-2");
    await wait(50);
    window.dispatchEvent(
      new Event("onpagehide" in self ? "pagehide" : "unload"),
    );
    await wait(50);

    // The library itself put the link's address and the // path into the
    // events it built, before the app's hook.
    const builtClick = beforeHook.find(({ event }) => event === "$autocapture");
    expect(JSON.stringify(builtClick?.properties)).toContain(UNPARSEABLE_LINK);
    expect(
      beforeHook
        .filter(({ event }) => event === "$pageview")
        .map(({ properties }) => properties.$pathname),
    ).toContain(DOUBLE_SLASH_PATH);

    const decoded = decodeRequests(transport.requests);
    const events = eventsIn(decoded);
    const byName = (name: string) =>
      events.filter(({ event }) => event === name);

    const click = byName("$autocapture")[0]?.properties;
    expect(click).toBeDefined();
    expect(click?.$elements_chain).toContain('attr__href=""');

    const pageviews = byName("$pageview").map(({ properties }) => properties);
    expect(pageviews.map((p) => [p.$current_url, p.$pathname])).toEqual([
      [`${ORIGIN}/dashboard/users/:id`, "/dashboard/users/:id"],
      [`${ORIGIN}/:id`, "/:id"],
      [`${ORIGIN}/dashboard/users/:id`, "/dashboard/users/:id"],
    ]);
    expect(pageviews[2]).toMatchObject({ $prev_pageview_pathname: "/:id" });

    expectNoMarkers(decoded);
  });
});
