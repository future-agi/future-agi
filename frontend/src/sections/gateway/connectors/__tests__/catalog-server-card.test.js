import { describe, expect, it } from "vitest";

import {
  appStatus,
  authType,
  connectableApps,
  currentProvider,
  deriveAppReadiness,
} from "../catalog-model";
import { addRequestBody, needsKey } from "../connect-request";

// The cards as GET /agentcc/connectors/catalog/ answers them (the server's
// test_connector_add_and_serve.py reads the same apps): the record's own
// fields, and for each provider this deployment serves its credential, account
// modes, URL variables and tools.
const TAVILY = {
  id: "tavily",
  name: "Tavily",
  description: "Web search, page extraction, site crawling and mapping.",
  vendor: { name: "Tavily", domains: ["tavily.com"] },
  eeCategory: "research",
  ee_category: "research",
  categories: ["research", "web-search"],
  group: "other",
  tags: ["search"],
  docs_url: "https://docs.tavily.com/documentation/mcp",
  icon: null,
  lifecycle: "active",
  default_provider: "api-key",
  auth_mode: "api_key",
  auth_kind: "api_key",
  availability: "available",
  connected: false,
  servers: [],
  providers: [
    {
      id: "api-key",
      app: "tavily",
      auth: {
        kind: "api_key",
        credentialParts: [{ in: "query", name: "tavilyApiKey", secret: true }],
      },
      version: "1.0.1",
      catalog_ref: "tavily/api-key@1.0.1",
      kind: "vendor_mcp",
      tier: "listed",
      lifecycle: "active",
      account_modes: ["agent"],
      transport: "http",
      url_template: "https://mcp.tavily.com/mcp/",
      url_variables: [],
      credential: {
        mode: "shared",
        kind: "api_key",
        header_name: "",
        in: "query",
        name: "tavilyApiKey",
        label: "API key",
        help: "",
        help_url: "https://docs.tavily.com/documentation/mcp",
      },
      tools: [],
    },
    {
      id: "managed",
      app: "tavily",
      auth: { kind: "managed_vendor" },
      version: "1.0.0",
      kind: "vendor_mcp",
      account_modes: ["agent"],
      url_variables: [],
      credential: {
        mode: "none",
        kind: "managed_vendor",
        managed_by_platform: true,
        managed_ready: false,
      },
      managed_ready: false,
      connect: { served: false, state: "unavailable" },
      tools: [],
    },
  ],
};

const NO_KEY = {
  id: "cloudflare-docs-mcp",
  name: "Cloudflare Docs",
  default_provider: "vendor-mcp",
  connected: false,
  servers: [],
  providers: [
    {
      id: "vendor-mcp",
      kind: "vendor_mcp",
      account_modes: ["agent"],
      url_variables: [],
      credential: {
        mode: "none",
        kind: null,
        header_name: "",
        in: "",
        name: "",
      },
      tools: [],
    },
  ],
};

// A provider this deployment has no way to connect carries no credential.
const HELD = {
  id: "stripe",
  name: "Stripe",
  status: "coming_soon",
  default_provider: null,
  connected: false,
  servers: [],
  providers: [
    { id: "futureagi-rest", kind: "rest", auth: { kind: "api_key" } },
  ],
};

const added = (app, server) => ({
  ...app,
  connected: true,
  servers: [
    {
      server_id: app.id,
      catalog_ref: `${app.id}/${app.default_provider}@1.0.1`,
      provider: app.default_provider,
      enabled: true,
      connected: true,
      reachable: true,
      healthy: true,
      discovered: true,
      tool_count: 2,
      status: "healthy",
      virtual_server: { slug: app.id, id: "vs_1" },
      ...server,
    },
  ],
});

describe("the catalogue as the server answers it", () => {
  it("offers a key app, an app without a key, and holds the rest", () => {
    const [tavily, noKey, held] = connectableApps([TAVILY, NO_KEY, HELD]);

    expect(tavily.providers.map((p) => p.id)).toEqual(["api-key"]);
    expect(tavily.default_provider).toBe("api-key");
    expect(authType(currentProvider(tavily).credential)).toBe("api_key");
    expect(needsKey(currentProvider(tavily).credential)).toBe(true);
    expect(addRequestBody(currentProvider(tavily), {}, "tvly-key")).toEqual({
      provider: "api-key",
      url_variables: {},
      credential: { value: "tvly-key" },
    });

    expect(authType(currentProvider(noKey).credential)).toBe("none");
    expect(addRequestBody(currentProvider(noKey))).toEqual({
      provider: "vendor-mcp",
      url_variables: {},
    });

    expect(appStatus(held)).toBe("coming_soon");
    expect(held.providers).toEqual([]);
  });

  it.each([
    ["a key", TAVILY, "shared", "key"],
    ["no key", NO_KEY, "none", "no_key"],
  ])("shows an app added with %s as connected", (_, app, mode, method) => {
    const [shown] = connectableApps([added(app, { credential_mode: mode })]);
    expect(appStatus(shown)).toBe("connected");
    expect(
      deriveAppReadiness(shown, { switchState: "on", catalogCurrent: true }),
    ).toMatchObject({
      confirmed: true,
      status: "connected",
      primary: { method, needsKey: false },
    });
  });

  it("asks for the key again once the server says none is sent", () => {
    const [shown] = connectableApps([
      added(TAVILY, {
        credential_mode: "shared",
        connected: false,
        healthy: null,
        discovered: false,
        tool_count: 0,
        status: "configured",
      }),
    ]);
    expect(
      deriveAppReadiness(shown, { switchState: "on", catalogCurrent: true }),
    ).toMatchObject({ confirmed: false, status: "needs_key" });
  });
});
