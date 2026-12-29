import { describe, expect, it } from "vitest";
import { deriveAppReadiness } from "../catalog-model";

import {
  appDocs,
  authLabel,
  authName,
  connectChoices,
  toolAccess,
} from "../catalog-model";

const key = (id, label, extra = {}) => ({
  id,
  credential: { mode: "shared", kind: "api_key", label, ...extra },
});
const signIn = (id) => ({
  id,
  credential: { mode: "per_user", kind: "oauth", label: "OAuth account" },
});

describe("authLabel", () => {
  it("is one plain label per auth type, whatever the catalog calls it", () => {
    expect(authLabel(key("pat", "Personal access token").credential)).toBe(
      "API key",
    );
    expect(
      authLabel(key("token", "MCP token", { kind: "bearer" }).credential),
    ).toBe("API key");
    expect(authLabel(signIn("mcp").credential)).toBe("Sign in");
    expect(authLabel({ mode: "none" })).toBe("No key");
  });

  it("reads the same as the drawer's Auth row (authName)", () => {
    for (const credential of [
      key("pat", "Personal access token").credential,
      signIn("mcp").credential,
      { mode: "none" },
    ]) {
      expect(authLabel(credential)).toBe(authName(credential));
    }
  });
});

describe("connectChoices", () => {
  const providers = [
    key("api-key", "API key"),
    signIn("mcp"),
    signIn("oauth-app"),
  ];

  it("offers two providers that read the same once, the default or first", () => {
    expect(
      connectChoices(providers, providers[0], "api-key").map((p) => p.id),
    ).toEqual(["api-key", "mcp"]);
    expect(
      connectChoices(providers, providers[0], "oauth-app").map((p) => p.id),
    ).toEqual(["api-key", "oauth-app"]);
  });

  it("keeps the provider in use", () => {
    expect(
      connectChoices(providers, providers[2], "api-key").map((p) => p.id),
    ).toEqual(["api-key", "oauth-app"]);
  });

  it("keeps two keys sent in different ways", () => {
    const keys = [
      key("header", "API key", { in: "header", header_name: "X-Key" }),
      key("url", "API key", { in: "url_variable" }),
    ];
    expect(connectChoices(keys, keys[0], "header")).toHaveLength(2);
  });
});

describe("appDocs", () => {
  const providers = [{ url_template: "https://mcp.example.test/mcp" }];

  it("marks a docs address that is the MCP endpoint", () => {
    expect(
      appDocs({ docs_url: "https://mcp.example.test/mcp/", providers }),
    ).toEqual({ url: "https://mcp.example.test/mcp/", endpoint: true });
  });

  it("keeps a docs page as docs, and drops a non-https address", () => {
    expect(
      appDocs({ docs_url: "https://example.test/docs", providers }),
    ).toEqual({ url: "https://example.test/docs", endpoint: false });
    expect(appDocs({ docs_url: "http://example.test/docs", providers })).toBe(
      null,
    );
  });
});

describe("toolAccess", () => {
  it("reads Read or Write from the tool, else from the catalog's tool", () => {
    expect(toolAccess({ read_only: true })).toBe("Read");
    expect(toolAccess({ read_only: false })).toBe("Write");
    expect(toolAccess({ access: "allowed" }, { read_only: false })).toBe(
      "Write",
    );
    expect(toolAccess({ access: "allowed" })).toBe(null);
  });
});

it("does not use another provider's offered auth to classify an unknown installed method", () => {
  expect(
    deriveAppReadiness(
      {
        providers: [
          { id: "key", credential: { kind: "api_key", mode: "shared" } },
        ],
        servers: [
          {
            provider: "retired",
            credential_mode: "shared",
            catalog_ref: "app/retired@1",
            connected: true,
            enabled: true,
          },
        ],
      },
      { catalogCurrent: true, switchState: "on" },
    ).methods[0],
  ).toMatchObject({ method: "unknown", confirmed: false });
});
