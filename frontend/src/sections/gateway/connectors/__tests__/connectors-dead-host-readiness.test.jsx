import React from "react";
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import {
  APP_STATUS,
  appAuthBadge,
  connectableApps,
  effectiveTier,
  heldReason,
  isManagedInstantApp,
  isOAuthApp,
  summarizeCatalogCounts,
  tierBadge,
} from "../catalog-model";
import { enrichFallbackCatalogApp } from "../managed-pricing";
import {
  UNREACHABLE_HOST_REASON,
  hasUnreachableHost,
} from "../unreachable-hosts";
import AppLogo from "../components/AppLogo";
import { APP_LOGOS } from "../app-logos.generated";

describe("connector dead-host and readiness rules", () => {
  it("flags verified NXDOMAIN/NODATA MCP hosts and dead-listed REST origins as unreachable, never available or verified", () => {
    const dustProvider = {
      id: "vendor-mcp",
      kind: "vendor_mcp",
      tier: "listed",
      catalog_ref: "dust/vendor-mcp@2026.12.09",
      url_template: "https://mcp.dust.tt/mcp",
      credential: { mode: "shared", kind: "api_key", label: "Dust API key" },
    };
    const bizzaboProvider = {
      id: "vendor-mcp",
      kind: "vendor_mcp",
      tier: "verified",
      url_template: "https://mcp.bizzabo.com/mcp",
      credential: { mode: "shared", kind: "api_key", label: "Bizzabo API key" },
    };
    // The unreachable set is generated from the probed dead-host list
    // (agentcc-gateway/catalog/connectors/dead-hosts.json), minus hosts an
    // active provider still serves. A managed REST provider is served from the
    // templated connectors host, so its dead upstream shows in the tool origin.
    const restManagedDead = {
      id: "managed",
      kind: "rest_openapi",
      tier: "listed",
      url_template: "https://{connectorsHost}/acumatica/mcp",
      tools: [
        {
          name: "list_employees",
          inputSchema: { "x-origin": "https://api.acumatica.com" },
        },
      ],
      credential: {
        mode: "none",
        kind: "managed_vendor",
        managed_by_platform: true,
      },
    };
    const templatedLive = {
      id: "rest",
      kind: "rest_openapi",
      tier: "listed",
      url_template: "https://{account}.api-us1.com/api/3",
      credential: {
        mode: "shared",
        kind: "api_key",
        label: "ActiveCampaign key",
      },
    };

    expect(hasUnreachableHost(dustProvider)).toBe(true);
    expect(hasUnreachableHost(bizzaboProvider)).toBe(true);
    expect(hasUnreachableHost(restManagedDead)).toBe(true);
    expect(hasUnreachableHost(templatedLive)).toBe(false);

    // Dead or unreviewed providers must never be upgraded to verified/official.
    expect(effectiveTier(dustProvider)).toBe("listed");
    expect(effectiveTier(bizzaboProvider)).toBeNull();
    expect(tierBadge(dustProvider)?.label).toBe("Not reviewed");
    expect(tierBadge(templatedLive)?.label).toBe("Not reviewed");

    const filtered = connectableApps([
      {
        id: "dust",
        name: "Dust",
        default_provider: "vendor-mcp",
        providers: [dustProvider],
      },
      {
        id: "activecampaign",
        name: "ActiveCampaign",
        default_provider: "rest",
        providers: [templatedLive],
      },
    ]);

    const dust = filtered.find((a) => a.id === "dust");
    expect(dust.status).toBe(APP_STATUS.COMING_SOON);
    expect(dust.unavailable_reason).toBe(UNREACHABLE_HOST_REASON);
    expect(dust.providers).toEqual([]);
    expect(heldReason(dust)).toMatch(/unreachable/i);

    const ac = filtered.find((a) => a.id === "activecampaign");
    expect(ac.status).not.toBe(APP_STATUS.COMING_SOON);
    expect(ac.providers).toHaveLength(1);
  });

  it("never fabricates managed_vendor or oauth2 providers in enrichFallbackCatalogApp", () => {
    const plainExa = {
      id: "exa",
      name: "Exa",
      default_provider: "api-key",
      providers: [
        {
          id: "api-key",
          credential: { mode: "shared", kind: "api_key", label: "Exa API key" },
        },
      ],
    };
    const enrichedExa = enrichFallbackCatalogApp(plainExa);
    expect(enrichedExa.providers).toHaveLength(1);
    expect(enrichedExa.supports_managed_instant).toBeUndefined();

    const plainGithub = {
      id: "github",
      name: "GitHub",
      default_provider: "remote-pat",
      providers: [
        {
          id: "remote-pat",
          credential: { mode: "shared", kind: "bearer", label: "GitHub PAT" },
        },
      ],
    };
    const enrichedGithub = enrichFallbackCatalogApp(plainGithub);
    expect(enrichedGithub.providers).toHaveLength(1);
    expect(enrichedGithub.supports_platform_oauth).toBeUndefined();
  });

  it("hides Enable instantly on self-hosted without managed keys and aligns card badges with connectable providers", () => {
    const rawCatalog = [
      {
        id: "parallel-search",
        name: "Parallel Search",
        default_provider: "managed",
        supports_managed_instant: true,
        auth_modes: ["managed_vendor", "api_key"],
        providers: [
          {
            id: "managed",
            url_template: "https://mcp.parallel.ai/mcp",
            credential: {
              mode: "none",
              kind: "managed_vendor",
              managed_by_platform: true,
            },
          },
          {
            id: "api-key",
            url_template: "https://mcp.parallel.ai/mcp",
            credential: {
              mode: "shared",
              kind: "api_key",
              label: "Parallel API key",
            },
          },
        ],
      },
      {
        id: "github",
        name: "GitHub",
        default_provider: "oauth",
        supports_platform_oauth: true,
        auth_modes: ["oauth2", "api_key"],
        providers: [
          {
            id: "oauth",
            credential: {
              mode: "per_user",
              kind: "oauth2",
              label: "GitHub OAuth",
            },
            connect: { served: false },
          },
          {
            id: "remote-pat",
            credential: { mode: "shared", kind: "bearer", label: "GitHub PAT" },
          },
        ],
      },
    ];

    const selfHosted = connectableApps(rawCatalog, {
      upstreamOAuth: true,
      managedInstantEnabled: false,
    });

    const parallel = selfHosted.find((a) => a.id === "parallel-search");
    expect(parallel.providers.map((p) => p.id)).toEqual(["api-key"]);
    expect(parallel.default_provider).toBe("api-key");
    expect(isManagedInstantApp(parallel)).toBe(false);
    expect(appAuthBadge(parallel)?.label).toBe("API Key");

    // GitHub has unserved OAuth -> card badge must say API Key, not OAuth · Key.
    const github = selfHosted.find((a) => a.id === "github");
    expect(github.providers.map((p) => p.id)).toEqual(["remote-pat"]);
    expect(isOAuthApp(github)).toBe(false);
    expect(appAuthBadge(github)?.label).toBe("API Key");
  });

  it("resolves backend inline SVG icons and twin-app/suite slugs safely in AppLogo", () => {
    const safeSvg =
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/></svg>';
    const unsafeSvg =
      '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>';

    const { container: inlineContainer } = renderMcp(
      <AppLogo
        app={{
          id: "custom-inline-app",
          name: "Custom Inline",
          icon: { light: safeSvg, dark: safeSvg },
        }}
      />,
    );
    const imgSrc = inlineContainer.querySelector("img")?.getAttribute("src");
    expect(imgSrc).toMatch(/^data:image\/svg\+xml;charset=utf-8,/);

    const { container: unsafeContainer } = renderMcp(
      <AppLogo
        app={{
          id: "unsafe-inline-app",
          name: "Unsafe App",
          icon: { light: unsafeSvg },
        }}
      />,
    );
    expect(unsafeContainer.querySelector("img")).toBeNull();
    expect(screen.getByText("UA")).toBeInTheDocument();

    const { container: twinContainer } = renderMcp(
      <AppLogo app={{ id: "github-remote-mcp", name: "GitHub Remote MCP" }} />,
    );
    expect(twinContainer.querySelector("img")?.getAttribute("src")).toBe(
      APP_LOGOS.github.light,
    );

    const { container: productSuiteContainer } = renderMcp(
      <AppLogo app={{ id: "cloudflare-docs-mcp", name: "Cloudflare Docs" }} />,
    );
    expect(
      productSuiteContainer.querySelector("img")?.getAttribute("src"),
    ).toBe(APP_LOGOS["cloudflare-docs-mcp"].light);

    const { container: suiteContainer } = renderMcp(
      <AppLogo
        app={{
          id: "cloudflare-unbundled-suite-demo",
          name: "Cloudflare Unbundled",
        }}
      />,
    );
    expect(suiteContainer.querySelector("img")?.getAttribute("src")).toBe(
      APP_LOGOS.cloudflare.light,
    );
  });

  it("blocks demo/placeholder REST origins without host_selector, preserves host_selector apps, and summarizes dynamic counts honestly", () => {
    const oktaPlaceholder = {
      id: "futureagi-rest",
      kind: "rest",
      tier: "listed",
      url_template: "https://runtime.example.test/okta/mcp",
      tools: [
        {
          name: "list_users",
          inputSchema: { "x-origin": "https://your-org.okta.com" },
        },
      ],
      credential: { mode: "shared", kind: "api_key", label: "Okta token" },
    };
    const akeneoDemo = {
      id: "futureagi-rest",
      kind: "rest",
      tier: "listed",
      url_template: "https://runtime.example.test/akeneo/mcp",
      tools: [
        {
          name: "list_products",
          inputSchema: { "x-origin": "https://demo.akeneo.com" },
        },
      ],
      credential: { mode: "shared", kind: "api_key", label: "Akeneo token" },
    };
    const shopifyWithHostSelector = {
      id: "futureagi-rest",
      kind: "rest",
      tier: "listed",
      url_template: "https://runtime.example.test/shopify/mcp",
      tools: [
        {
          name: "shopify_graphql_query",
          inputSchema: { "x-origin": "https://your-store.myshopify.com" },
        },
      ],
      credential: {
        mode: "shared",
        kind: "api_key",
        label: "Shopify token",
        customer_parts: [{ name: "X-Shopify-Shop-URL", kind: "host_selector" }],
      },
    };

    expect(hasUnreachableHost(oktaPlaceholder)).toBe(true);
    expect(hasUnreachableHost(akeneoDemo)).toBe(true);
    expect(hasUnreachableHost(shopifyWithHostSelector)).toBe(false);

    const filtered = connectableApps([
      {
        id: "okta",
        name: "Okta",
        default_provider: "futureagi-rest",
        providers: [oktaPlaceholder],
      },
      {
        id: "akeneo",
        name: "Akeneo",
        default_provider: "futureagi-rest",
        providers: [akeneoDemo],
      },
      {
        id: "shopify",
        name: "Shopify",
        default_provider: "futureagi-rest",
        providers: [shopifyWithHostSelector],
      },
    ]);
    expect(filtered.find((a) => a.id === "okta").status).toBe(
      APP_STATUS.COMING_SOON,
    );
    expect(filtered.find((a) => a.id === "akeneo").status).toBe(
      APP_STATUS.COMING_SOON,
    );
    expect(filtered.find((a) => a.id === "shopify").status).not.toBe(
      APP_STATUS.COMING_SOON,
    );

    const counts = summarizeCatalogCounts(filtered);
    expect(counts).toEqual({
      total: 3,
      connectable: 1,
      comingSoon: 2,
      verified: 0,
      listed: 3,
      inlineTools: 1,
      uniqueApps: 3,
      connectionMethods: 1,
    });
  });
});
