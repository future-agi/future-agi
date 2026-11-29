import { describe, expect, it, vi } from "vitest";
import type { CaptureResult } from "posthog-js";
import {
  projectEventPageAddresses,
  projectFlagPersonAddresses,
  projectPageAddress,
} from "../posthog-page-address";

const STATE = `?primaryTraceFilter=${encodeURIComponent(
  '[{"column_id":"CUSTNAME7Q"}]',
)}#frag-HASHMARK5`;

const event = (overrides: Partial<CaptureResult>): CaptureResult => ({
  uuid: "synthetic-uuid",
  event: "$pageview",
  properties: {},
  ...overrides,
});

describe("projectPageAddress", () => {
  it.each([
    [
      `https://app.example.test/dashboard/observe/p1/llm-tracing${STATE}`,
      "https://app.example.test/dashboard/observe/p1/llm-tracing",
    ],
    ["https://app.example.test", "https://app.example.test/"],
    ["http://localhost:3000/a/b?x=1", "http://localhost:3000/a/b"],
    [
      `/dashboard/observe/p1/llm-tracing${STATE}`,
      "/dashboard/observe/p1/llm-tracing",
    ],
    ["/dashboard/develop", "/dashboard/develop"],
    ["//cdn.example.test/a?x=1", "//cdn.example.test/a"],
  ])("sends %s as %s", (address, expected) => {
    expect(projectPageAddress(address)).toBe(expected);
  });

  it.each([
    ["/shared/SYNTHETIC-LINK-CODE-9c2a?view=1", "/shared/:token"],
    [
      "https://app.example.test/auth/jwt/verify/synthetic-user/SYNTHETIC-CODE#x",
      "https://app.example.test/auth/jwt/verify/:uuid/:token",
    ],
  ])(
    "reports the one-time-code link %s by its route pattern",
    (address, expected) => {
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
          $current_url: `https://app.example.test/a${STATE}`,
          $pathname: "/shared/SYNTHETIC-LINK-CODE-1",
          $referrer: "https://search.example.test/r?q=REFQ3",
          $referring_domain: "search.example.test",
          $session_entry_url: `https://app.example.test/a${STATE}`,
          $prev_pageview_pathname: "/a",
          $external_click_url: "https://docs.example.test/p?ref=HREFQ8",
          utm_source: "newsletter",
          plan: "team",
          count: 3,
          $web_vitals_LCP_event: {
            name: "LCP",
            $current_url: `https://app.example.test/a${STATE}`,
          },
        },
        $set: { email: "synthetic@example.test" },
        $set_once: {
          $initial_current_url: `https://app.example.test/a${STATE}`,
          $initial_referrer: "$direct",
          $current_url: `https://app.example.test/a${STATE}`,
        },
      }),
    );

    expect(sent?.event).toBe("$pageview");
    expect(sent?.properties).toEqual({
      $current_url: "https://app.example.test/a",
      $pathname: "/shared/:token",
      $referrer: "https://search.example.test/r",
      $referring_domain: "search.example.test",
      $session_entry_url: "https://app.example.test/a",
      $prev_pageview_pathname: "/a",
      $external_click_url: "https://docs.example.test/p",
      utm_source: "newsletter",
      plan: "team",
      count: 3,
      $web_vitals_LCP_event: {
        name: "LCP",
        $current_url: "https://app.example.test/a",
      },
    });
    expect(sent?.$set).toEqual({ email: "synthetic@example.test" });
    expect(sent?.$set_once).toEqual({
      $initial_current_url: "https://app.example.test/a",
      $initial_referrer: "$direct",
      $current_url: "https://app.example.test/a",
    });
  });

  it("projects link targets in autocapture element data", () => {
    const sent = projectEventPageAddresses(
      event({
        event: "$autocapture",
        properties: {
          $elements: [
            { tag_name: "a", attr__href: "/graphs?linkState=HREFQ8#top" },
            { tag_name: "div", attr__class: "row" },
          ],
          $elements_chain:
            'a:attr__href="/graphs?linkState=HREFQ8"href="?tab=HREFQ8"nth-child="1";div.row:nth-child="2"',
        },
      }),
    );

    expect(sent?.properties.$elements).toEqual([
      { tag_name: "a", attr__href: "/graphs" },
      { tag_name: "div", attr__class: "row" },
    ]);
    expect(sent?.properties.$elements_chain).toBe(
      'a:attr__href="/graphs"href=""nth-child="1";div.row:nth-child="2"',
    );
  });

  it("merges heatmap data recorded on the same page", () => {
    const sent = projectEventPageAddresses(
      event({
        event: "$$heatmap",
        properties: {
          $heatmap_data: {
            "https://app.example.test/a?x=1": [{ x: 1 }],
            "https://app.example.test/a?x=2": [{ x: 2 }],
          },
        },
      }),
    );

    expect(sent?.properties.$heatmap_data).toEqual({
      "https://app.example.test/a": [{ x: 1 }, { x: 2 }],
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
              data: { href: `https://app.example.test/a${STATE}`, width: 1 },
              timestamp: 1,
            },
            fullSnapshot,
            {
              type: 5,
              data: {
                tag: "$pageview",
                payload: { href: `https://app.example.test/b${STATE}` },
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
        data: { href: "https://app.example.test/a", width: 1 },
        timestamp: 1,
      },
      fullSnapshot,
      {
        type: 5,
        data: {
          tag: "$pageview",
          payload: { href: "https://app.example.test/b" },
        },
        timestamp: 3,
      },
      {
        type: 5,
        data: { tag: "$url_changed", payload: { href: "/c" } },
        timestamp: 4,
      },
    ]);
  });

  it("does not change the event it is given and passes null through", () => {
    const original = event({
      properties: { $current_url: `https://app.example.test/a${STATE}` },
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

  it("sets the stored first page address and referrer as origin + path, without reloading flags", () => {
    const { ph, setPersonPropertiesForFlags } = instance({
      $initial_person_info: {
        r: "https://search.example.test/r?q=REFQ3",
        u: `https://app.example.test/shared/SYNTHETIC-CODE${STATE}`,
      },
    });
    projectFlagPersonAddresses(ph);
    expect(setPersonPropertiesForFlags).toHaveBeenCalledWith(
      {
        $initial_referrer: "https://search.example.test/r",
        $initial_current_url: "https://app.example.test/shared/:token",
        $initial_pathname: "/shared/:token",
      },
      false,
    );
  });

  it("does nothing when the flag person properties already match or nothing is stored", () => {
    const current = instance({
      $initial_person_info: {
        r: "$direct",
        u: "https://app.example.test/a?x=1",
      },
      $stored_person_properties: {
        $initial_referrer: "$direct",
        $initial_current_url: "https://app.example.test/a",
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
