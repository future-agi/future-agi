import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import {
  ENDPOINT_UNREACHABLE_REASON,
  UNREACHABLE_CONNECTOR_HOSTS,
  classifyProviderAuth,
  extractProviderHost,
  filterAppProviders,
  getPrimaryConnectAction,
  hasUnreachableHost,
  isPlaceholderOrDemoHost,
  rankProvidersOAuthFirst,
  searchAndPaginateCatalog,
  summarizeCatalogCounts,
} from "../catalogFilters";
import { UNREACHABLE_CONNECTOR_HOSTS as GENERATED_DEAD_HOSTS } from "../unreachable-hosts";
import { fetchCatalogPages } from "../useConnectorCatalogSearch";

describe("catalogFilters", () => {
  it("extracts normalized hosts and rejects templated authorities", () => {
    expect(extractProviderHost("https://api.github.com/v1/repos")).toBe(
      "api.github.com",
    );
    expect(extractProviderHost("https://{tenant}.zendesk.com/api")).toBeNull();
    expect(extractProviderHost("")).toBeNull();
  });

  it("filters dead and placeholder hosts while honoring exemptions", () => {
    expect(isPlaceholderOrDemoHost("demo.vendor.io")).toBe(true);
    expect(isPlaceholderOrDemoHost("sandbox-api.vendor.io")).toBe(true);
    expect(isPlaceholderOrDemoHost("sub.moodledemo.net")).toBe(true);
    expect(isPlaceholderOrDemoHost("api.stripe.com")).toBe(false);

    expect(
      hasUnreachableHost({
        id: "dead",
        url_template: "https://api.alation.com/v1",
      }),
    ).toBe(true);

    expect(
      hasUnreachableHost({
        id: "tenant",
        url_template: "https://demo.vendor.io/v1",
        credential: {
          kind: "api_key",
          customer_parts: [{ kind: "host_selector" }],
        },
      }),
    ).toBe(false);

    expect(
      hasUnreachableHost({
        id: "salesforce-sandbox-oauth",
        url_template: "https://test.salesforce.com/services/oauth2/token",
        credential: { kind: "oauth2" },
      }),
    ).toBe(false);
  });

  it("ranks OAuth providers ahead of managed and API key providers", () => {
    const apiKey = {
      id: "slack-key",
      tier: "verified",
      credential: { kind: "api_key" },
    };
    const managed = {
      id: "slack-managed",
      tier: "listed",
      credential: { kind: "managed" },
    };
    const oauth = {
      id: "slack-oauth",
      tier: "verified",
      credential: { kind: "oauth2" },
    };

    expect(classifyProviderAuth(oauth)).toBe("oauth");
    expect(
      rankProvidersOAuthFirst([apiKey, managed, oauth]).map((p) => p.id),
    ).toEqual(["slack-oauth", "slack-managed", "slack-key"]);

    const action = getPrimaryConnectAction({
      id: "slack",
      name: "Slack",
      providers: [apiKey, oauth],
    });
    expect(action).toEqual({ mode: "oauth", label: "Continue with Slack" });
  });

  it("marks apps with only unreachable hosts as coming_soon", () => {
    const filtered = filterAppProviders({
      id: "dead-app",
      name: "Dead App",
      providers: [{ id: "p1", url_template: "https://api.alation.com/v1" }],
    });
    expect(filtered.status).toBe("coming_soon");
    expect(filtered.unavailable_reason).toBe(ENDPOINT_UNREACHABLE_REASON);
  });

  it("computes honest dynamic counts and searches 1000 apps under 1.5s", () => {
    const apps = Array.from({ length: 1000 }, (_, i) => ({
      id: `app-${i}`,
      name: i % 10 === 0 ? `Slack Workspace ${i}` : `Connector ${i}`,
      category: i % 10 === 0 ? "messaging" : "productivity",
      providers: [
        {
          id: `p-${i}`,
          tier: i % 20 === 0 ? "verified" : "listed",
          url_template: `https://api.vendor${i}.com/v1`,
          credential: { kind: i % 10 === 0 ? "oauth2" : "api_key" },
          tools: [{ name: "list" }],
        },
      ],
    }));

    const t0 = performance.now();
    const res = searchAndPaginateCatalog(apps, {
      query: "slack",
      category: "messaging",
      page: 1,
      limit: 25,
    });
    const elapsedMs = performance.now() - t0;

    expect(elapsedMs).toBeLessThan(1500);
    expect(res.count).toBe(100);
    expect(res.results).toHaveLength(25);
    expect(res.totalPages).toBe(4);
    expect(res.next).toBe(2);
    expect(res.summary.verified).toBe(50);
    expect(res.summary.listed).toBe(50);
    expect(res.summary.oauthReady).toBe(100);

    const directCounts = summarizeCatalogCounts(apps.slice(0, 2));
    expect(directCounts.verified).toBe(1);
    expect(directCounts.listed).toBe(1);
  });

  it("streams page 1 immediately via onPartial before remaining pages finish", async () => {
    const partials = [];
    const pages = {
      1: {
        results: [{ id: "a1", name: "GitHub", providers: [] }],
        next: 2,
        total_pages: 2,
      },
      2: {
        results: [{ id: "a2", name: "Slack", providers: [] }],
        next: null,
        total_pages: 2,
      },
    };
    const finalResult = await fetchCatalogPages({
      fetchPage: async (page) => pages[page],
      onPartial: (snap) => partials.push(snap),
    });
    expect(partials).toHaveLength(1);
    expect(partials[0].isPartial).toBe(true);
    expect(partials[0].apps).toHaveLength(1);
    expect(finalResult.isPartial).toBe(false);
    expect(finalResult.apps).toHaveLength(2);
  });

  it("keeps UNREACHABLE_CONNECTOR_HOSTS in parity with dead-hosts.json and re-elects defaultProvider", () => {
    expect(UNREACHABLE_CONNECTOR_HOSTS).toBe(GENERATED_DEAD_HOSTS);
    for (const deadHost of [
      "mcp.yokoy.io",
      "mcp.wolframalpha.com",
      "mcp.dashlane.com",
      "mcp.bugcrowd.com",
      "api.alation.com",
    ]) {
      expect(UNREACHABLE_CONNECTOR_HOSTS.has(deadHost)).toBe(true);
    }
    for (const liveHost of ["admin.googleapis.com", "api.github.com"]) {
      expect(UNREACHABLE_CONNECTOR_HOSTS.has(liveHost)).toBe(false);
    }

    const deadHostsFile = path.resolve(
      path.dirname(fileURLToPath(import.meta.url)),
      "../../../../../agentcc-gateway/catalog/connectors/dead-hosts.json",
    );
    if (fs.existsSync(deadHostsFile)) {
      const recorded = JSON.parse(fs.readFileSync(deadHostsFile, "utf8"));
      for (const host of recorded.hosts || []) {
        expect(UNREACHABLE_CONNECTOR_HOSTS.has(host)).toBe(true);
      }
    }

    const filtered = filterAppProviders({
      id: "multi",
      name: "Multi",
      default_provider: "dead-mcp",
      providers: [
        { id: "dead-mcp", url_template: "https://mcp.yokoy.io/mcp" },
        {
          id: "live-oauth",
          url_template: "https://api.github.com/v1",
          credential: { kind: "oauth2" },
        },
      ],
    });
    expect(filtered.status).not.toBe("coming_soon");
    expect(filtered.default_provider).toBe("live-oauth");
    expect(filtered.providers.map((p) => p.id)).toEqual(["live-oauth"]);
  });
});
