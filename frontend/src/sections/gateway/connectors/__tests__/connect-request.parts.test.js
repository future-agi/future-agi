import { describe, expect, it } from "vitest";

import {
  addRequestBody,
  connectedText,
  partChoices,
  partValueProblems,
} from "../connect-request";

const REGION = {
  in: "header",
  name: "X-Region-URL",
  label: "API region URL",
  kind: "host_selector",
  host_match: "exact",
  hosts: ["api.acme.example.com", "api.eu.acme.example.com"],
};
const ORG = { in: "header", name: "X-Org-Id", label: "Organization ID" };
// A REST provider's shop: the customer's own host under the vendor's domain.
const SHOP = {
  in: "header",
  name: "X-Shop-URL",
  label: "Shop domain",
  kind: "host_selector",
  host_match: "subdomain",
  hosts: ["myshopify.com"],
  placeholder: "https://your-store.myshopify.com",
};
const card = (parts) => ({
  id: "acme-rest",
  credential: { mode: "shared", kind: "api_key", customer_parts: parts },
});

describe("partChoices", () => {
  it("offers https://<host> for each host of a host selector", () => {
    expect(partChoices(REGION)).toEqual([
      { value: "https://api.acme.example.com", label: "api.acme.example.com" },
      {
        value: "https://api.eu.acme.example.com",
        label: "api.eu.acme.example.com",
      },
    ]);
  });

  it("reads a labelled host as its label alone, still choosing none", () => {
    const labelled = {
      ...REGION,
      host_labels: {
        "api.acme.example.com": "US",
        "api.eu.acme.example.com": "EU",
      },
    };
    expect(partChoices(labelled)).toEqual([
      { value: "https://api.acme.example.com", label: "US" },
      { value: "https://api.eu.acme.example.com", label: "EU" },
    ]);
  });

  it("reads an unlabelled host as the host alone", () => {
    const some = {
      ...REGION,
      host_labels: { "api.eu.acme.example.com": "EU" },
    };
    expect(partChoices(some).map((choice) => choice.label)).toEqual([
      "api.acme.example.com",
      "EU",
    ]);
  });

  it("offers none for a part typed freely or one that also takes a port", () => {
    expect(partChoices(ORG)).toBeNull();
    expect(partChoices({ ...REGION, ports: [8443] })).toBeNull();
  });

  it("offers none for a host the customer types under the vendor's domain", () => {
    expect(partChoices(SHOP)).toBeNull();
    // A selector that does not say how its host is named takes the
    // gateway's rule, a host on the vendor's domain, typed.
    expect(partChoices({ ...REGION, host_match: undefined })).toBeNull();
  });
});

describe("addRequestBody with customer parts", () => {
  it("carries the declared parts as part_values and drops other names", () => {
    expect(
      addRequestBody(card([REGION, ORG]), {}, "k", null, {
        "X-Org-Id": "org-7",
        "X-Region-URL": "",
        "X-Other": "x",
      }),
    ).toEqual({
      provider: "acme-rest",
      url_variables: {},
      part_values: { "X-Org-Id": "org-7" },
      credential: { value: "k" },
    });
  });

  it("sends no part_values for a provider with no customer parts", () => {
    expect(addRequestBody(card(undefined), {}, "k", null, { a: "b" })).toEqual({
      provider: "acme-rest",
      url_variables: {},
      credential: { value: "k" },
    });
  });
});

describe("partValueProblems", () => {
  it("requires every declared part", () => {
    expect(partValueProblems(card([REGION, ORG]), {})).toEqual({
      "X-Region-URL": "Choose one.",
      "X-Org-Id": "Required.",
    });
  });

  it("accepts a listed choice and refuses another value for a host selector", () => {
    const provider = card([REGION]);
    expect(
      partValueProblems(provider, {
        "X-Region-URL": "https://api.eu.acme.example.com",
      }),
    ).toEqual({});
    expect(
      partValueProblems(provider, { "X-Region-URL": "https://evil.example" }),
    ).toEqual({ "X-Region-URL": "Choose one of the listed values." });
  });

  it("holds a typed part to the printable, no-space rule", () => {
    expect(partValueProblems(card([ORG]), { "X-Org-Id": "a b" })).toEqual({
      "X-Org-Id": "Use printable characters with no space, at most 253.",
    });
  });
});

// The rule is the server's (mcp_credential_placement.host_selector_problem
// and rest_host_selector_problem, credtemplate.CheckHostSelector in the
// gateway), with the record's host match: "subdomain" is a host under the
// declared domain, never the domain itself.
describe("partValueProblems for a host the customer types", () => {
  const rest = { ...card([SHOP]), kind: "rest" };
  const problem = (value, provider = rest) =>
    partValueProblems(provider, { "X-Shop-URL": value })["X-Shop-URL"] ?? null;
  const UNDER =
    "Enter your own address under myshopify.com, such as https://your-store.myshopify.com.";

  it("accepts the customer's own host under the declared domain", () => {
    expect(problem("https://acme.myshopify.com")).toBeNull();
    expect(problem("https://shop-1.eu.myshopify.com")).toBeNull();
  });

  it("refuses the bare domain and a host that only ends like it", () => {
    expect(problem("https://myshopify.com")).toBe(UNDER);
    expect(problem("https://notmyshopify.com")).toBe(UNDER);
    expect(problem("https://acme.myshopify.com.evil.example")).toBe(UNDER);
    expect(problem("acme.myshopify.com")).toBe(
      "Start the address with https://.",
    );
    expect(problem("http://acme.myshopify.com")).toBe(
      "Start the address with https://.",
    );
  });

  it("holds the value to the server's host rule", () => {
    const alone =
      "Enter the address alone, with no user name, query or fragment.";
    expect(problem("https://user@acme.myshopify.com")).toBe(alone);
    expect(problem("https://acme.myshopify.com?x=1")).toBe(alone);
    expect(problem("https://acme.myshopify.com:8443")).toBe(
      "Leave out the port.",
    );
    expect(problem("https://10.0.0.1")).toBe(
      "Enter a host name, not an IP address.",
    );
    expect(problem("https://ac_me.myshopify.com")).toBe(
      "Use only letters, digits, hyphens and dots in the host.",
    );
  });

  it("takes a REST host in lower case with no path", () => {
    expect(problem("https://Acme.myshopify.com")).toBe(
      "Write the address in lower case.",
    );
    expect(problem("https://acme.myshopify.com/")).toBe(
      "Enter the address with no path or trailing slash.",
    );
    expect(problem("https://acme.myshopify.com/admin")).toBe(
      "Enter the address with no path or trailing slash.",
    );
  });

  it("takes a plain path for a selector that is not a REST provider's", () => {
    const vendor = card([{ ...SHOP, host_match: undefined }]);
    expect(problem("https://acme.myshopify.com/graphql/", vendor)).toBeNull();
    // With no host match the gateway's rule holds: the domain or under it.
    expect(problem("https://myshopify.com", vendor)).toBeNull();
    expect(problem("https://acme.myshopify.com/a/../b", vendor)).toBe(
      "Enter a path with no . or .. segment.",
    );
  });
});

describe("connectedText", () => {
  const MAILGUN = {
    ...REGION,
    label: "Region",
    host_labels: {
      "api.acme.example.com": "US",
      "api.eu.acme.example.com": "EU",
    },
  };

  it("names a labelled host by its label and the part", () => {
    expect(
      connectedText("Mailgun", card([MAILGUN]), {
        "X-Region-URL": "https://api.eu.acme.example.com",
      }),
    ).toBe("Connected to Mailgun. EU region.");
  });

  it("names a typed host by the host", () => {
    expect(
      connectedText("Shopify", card([SHOP]), {
        "X-Shop-URL": "https://acme.myshopify.com",
      }),
    ).toBe("Connected to Shopify. acme.myshopify.com.");
  });

  it("is the plain sentence with no host to name", () => {
    expect(connectedText("Acme", card([ORG]), { "X-Org-Id": "o" })).toBe(
      "Connected to Acme.",
    );
    expect(connectedText("Acme", card([SHOP]), undefined)).toBe(
      "Connected to Acme.",
    );
  });
});
