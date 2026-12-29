import { describe, expect, it } from "vitest";

import {
  connectedOnText,
  connectionPlaces,
  disconnectKeyText,
  hostSegments,
  idSegments,
  inCatalogOrder,
  maskedKey,
  placeWords,
} from "./connection-summary";

describe("hostSegments", () => {
  it("cuts after each dot only, never at a hyphen inside a label", () => {
    expect(hostSegments("walkacct.api-us1.com")).toEqual([
      "walkacct.",
      "api-us1.",
      "com",
    ]);
    expect(hostSegments("localhost")).toEqual(["localhost"]);
  });

  it("cuts a URL after its slashes too, once after each run", () => {
    expect(hostSegments("https://walk.example.test/v3")).toEqual([
      "https://",
      "walk.",
      "example.",
      "test/",
      "v3",
    ]);
  });
});

describe("idSegments", () => {
  it("cuts an ID or address after its separators only", () => {
    expect(idSegments("walk_dom_0001")).toEqual(["walk_", "dom_", "0001"]);
    expect(idSegments("gid://shopify/Product/1")).toEqual([
      "gid://",
      "shopify/",
      "Product/",
      "1",
    ]);
    expect(idSegments("walk-0001@example.test")).toEqual([
      "walk-",
      "0001@",
      "example.",
      "test",
    ]);
    expect(idSegments("walkdom0001")).toEqual(["walkdom0001"]);
  });
});

describe("connectionPlaces", () => {
  const provider = {
    credential: {
      customer_parts: [
        {
          name: "X-Region",
          kind: "host_selector",
          label: "Region",
          host_labels: { "api.example.test": "US" },
        },
        { name: "X-Shop", kind: "host_selector", label: "Shop domain" },
        { name: "X-Org", label: "Organization ID" },
      ],
    },
  };

  it("names a labelled region with its host, a shop by its host", () => {
    expect(
      connectionPlaces(provider, {
        "X-Region": "https://api.example.test",
        "X-Shop": "https://test-shop.example.test",
        "X-Org": "org-test-1",
      }).map(({ label, value }) => [label, value]),
    ).toEqual([
      ["Region", "US (api.example.test)"],
      ["Shop domain", "test-shop.example.test"],
      ["Organization ID", "org-test-1"],
    ]);
  });

  it("is empty without part values", () => {
    expect(connectionPlaces(provider, undefined)).toEqual([]);
  });
});

describe("inCatalogOrder", () => {
  it("puts the catalog's order first, then the rest by name", () => {
    const catalog = [{ name: "b" }, { name: "a" }];
    const listed = [{ name: "z" }, { name: "a" }, { name: "c" }, { name: "b" }];
    expect(inCatalogOrder(listed, catalog).map((t) => t.name)).toEqual([
      "b",
      "a",
      "c",
      "z",
    ]);
  });

  it("is the same whichever order the tools come in", () => {
    const catalog = [{ name: "x" }, { name: "y" }];
    const one = inCatalogOrder([{ name: "y" }, { name: "x" }], catalog);
    const two = inCatalogOrder([{ name: "x" }, { name: "y" }], catalog);
    expect(one).toEqual(two);
  });
});

// Mailgun-, ActiveCampaign- and Mailjet-shaped cards, with synthetic hosts.
const REGION_CARD = {
  credential: {
    customer_parts: [
      {
        name: "X-Region-URL",
        kind: "host_selector",
        label: "Region",
        host_match: "exact",
        hosts: ["api.mail.example.test", "api.eu.mail.example.test"],
        host_labels: {
          "api.mail.example.test": "US",
          "api.eu.mail.example.test": "EU",
        },
      },
    ],
  },
};
const ACCOUNT_CARD = {
  credential: {
    customer_parts: [
      {
        name: "X-Account-URL",
        kind: "host_selector",
        label: "Account host",
        host_match: "subdomain",
        hosts: ["crm.example.test"],
      },
    ],
  },
};

describe("connectedOnText", () => {
  const now = new Date(2026, 10, 25, 20, 0).getTime();

  it("names the day as well as the time, even today", () => {
    expect(
      connectedOnText(new Date(2026, 10, 25, 19, 24).toISOString(), { now }),
    ).toBe("Nov 25, 07:24 PM");
    expect(
      connectedOnText(new Date(2026, 10, 20, 9, 5).toISOString(), { now }),
    ).toBe("Nov 20, 09:05 AM");
  });

  it("adds the year when it is not this year, and is empty when unreadable", () => {
    expect(
      connectedOnText(new Date(2025, 11, 31, 23, 59).toISOString(), { now }),
    ).toBe("Dec 31, 2025, 11:59 PM");
    expect(connectedOnText("not a time", { now })).toBe("");
    expect(connectedOnText(null, { now })).toBe("");
  });
});

describe("maskedKey", () => {
  it("is the mask and the four characters the API gives, or null", () => {
    expect(maskedKey({ key_hint: "0001" })).toBe("••••0001");
    expect(maskedKey({ key_hint: "001" })).toBeNull();
    expect(maskedKey({})).toBeNull();
    expect(maskedKey(null)).toBeNull();
  });
});

describe("placeWords", () => {
  it("reads a labelled region as its label and the part's label", () => {
    expect(
      placeWords(REGION_CARD, {
        "X-Region-URL": "https://api.mail.example.test",
      }),
    ).toBe("US region");
  });

  it("reads a typed host as the host, and nothing when there is no host", () => {
    expect(
      placeWords(ACCOUNT_CARD, {
        "X-Account-URL": "https://walkacct.crm.example.test",
      }),
    ).toBe("walkacct.crm.example.test");
    expect(placeWords(ACCOUNT_CARD, {})).toBeNull();
    expect(placeWords({ credential: {} }, null)).toBeNull();
  });
});

describe("disconnectKeyText", () => {
  it("names the key's ending and its region", () => {
    expect(
      disconnectKeyText("Mailgun", REGION_CARD, {
        key_hint: "0001",
        part_values: { "X-Region-URL": "https://api.mail.example.test" },
      }),
    ).toBe(
      "The key ••••0001 (US region) is deleted, and agents can no longer call Mailgun's tools through the gateway.",
    );
  });

  it("names the host when the key has no hint, and neither when both are unknown", () => {
    expect(
      disconnectKeyText("ActiveCampaign", ACCOUNT_CARD, {
        part_values: { "X-Account-URL": "https://walkacct.crm.example.test" },
      }),
    ).toBe(
      "The stored key (walkacct.crm.example.test) is deleted, and agents can no longer call ActiveCampaign's tools through the gateway.",
    );
    expect(disconnectKeyText("Mailjet", { credential: {} }, {})).toBe(
      "Its stored key is deleted, and agents can no longer call Mailjet's tools through the gateway.",
    );
  });
});
