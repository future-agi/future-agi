// Canonical fallback metadata for the 26 platform-managed Instant Connectors
// and OAuth-first SaaS connectors. Backend API responses (`managed_pricing`,
// `supports_managed_instant`, `auth_modes`) always take precedence when present.

const INSTANT_MANAGED_RATES = {
  "parallel-search": {
    unit: "search",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://parallel.ai/pricing",
  },
  "parallel-task": {
    unit: "task",
    billed_usd_per_unit: "0.03",
    free_on_failure: true,
    vendor_pricing_url: "https://parallel.ai/pricing",
  },
  exa: {
    unit: "search",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://exa.ai/pricing",
  },
  firecrawl: {
    unit: "page",
    billed_usd_per_unit: "0.0012",
    free_on_failure: true,
    vendor_pricing_url: "https://www.firecrawl.dev/pricing",
  },
  perplexity: {
    unit: "query",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://docs.perplexity.ai/guides/pricing",
  },
  tavily: {
    unit: "search",
    billed_usd_per_unit: "0.0096",
    free_on_failure: true,
    vendor_pricing_url: "https://tavily.com/pricing",
  },
  "brave-search": {
    unit: "search",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://brave.com/search/api/",
  },
  "jina-ai": {
    unit: "page",
    billed_usd_per_unit: "0.0012",
    free_on_failure: true,
    vendor_pricing_url: "https://jina.ai/reader/",
  },
  serper: {
    unit: "search",
    billed_usd_per_unit: "0.0012",
    free_on_failure: true,
    vendor_pricing_url: "https://serper.dev/pricing",
  },
  serpapi: {
    unit: "search",
    billed_usd_per_unit: "0.018",
    free_on_failure: true,
    vendor_pricing_url: "https://serpapi.com/pricing",
  },
  apify: {
    unit: "call",
    billed_usd_per_unit: "0.012",
    free_on_failure: true,
    vendor_pricing_url: "https://apify.com/pricing",
  },
  browserbase: {
    unit: "session",
    billed_usd_per_unit: "0.024",
    free_on_failure: true,
    vendor_pricing_url: "https://www.browserbase.com/pricing",
  },
  scrapegraphai: {
    unit: "page",
    billed_usd_per_unit: "0.012",
    free_on_failure: true,
    vendor_pricing_url: "https://scrapegraphai.com/pricing",
  },
  "spider-cloud": {
    unit: "page",
    billed_usd_per_unit: "0.0006",
    free_on_failure: true,
    vendor_pricing_url: "https://spider.cloud/pricing",
  },
  "wolfram-alpha": {
    unit: "query",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://products.wolframalpha.com/api/pricing",
  },
  openweather: {
    unit: "call",
    billed_usd_per_unit: "0.0018",
    free_on_failure: true,
    vendor_pricing_url: "https://openweathermap.org/price",
  },
  "sec-edgar": {
    unit: "query",
    billed_usd_per_unit: "0.0006",
    free_on_failure: true,
    vendor_pricing_url: "https://www.sec.gov/edgar/sec-api-documentation",
  },
  kagi: {
    unit: "search",
    billed_usd_per_unit: "0.03",
    free_on_failure: true,
    vendor_pricing_url: "https://help.kagi.com/kagi/api/search.html",
  },
  "you-com": {
    unit: "search",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://api.you.com/pricing",
  },
  diffbot: {
    unit: "page",
    billed_usd_per_unit: "0.012",
    free_on_failure: true,
    vendor_pricing_url: "https://www.diffbot.com/pricing/",
  },
  scrapingbee: {
    unit: "page",
    billed_usd_per_unit: "0.0024",
    free_on_failure: true,
    vendor_pricing_url: "https://www.scrapingbee.com/pricing/",
  },
  zenrows: {
    unit: "page",
    billed_usd_per_unit: "0.0024",
    free_on_failure: true,
    vendor_pricing_url: "https://www.zenrows.com/pricing",
  },
  linkup: {
    unit: "search",
    billed_usd_per_unit: "0.006",
    free_on_failure: true,
    vendor_pricing_url: "https://www.linkup.so/pricing",
  },
  valyu: {
    unit: "search",
    billed_usd_per_unit: "0.0072",
    free_on_failure: true,
    vendor_pricing_url: "https://www.valyu.network/pricing",
  },
  "arxiv-papers-mcp": {
    unit: "query",
    billed_usd_per_unit: "0.0006",
    free_on_failure: true,
    vendor_pricing_url: "https://info.arxiv.org/help/api/index.html",
  },
  "noaa-weather-mcp": {
    unit: "query",
    billed_usd_per_unit: "0.0006",
    free_on_failure: true,
    vendor_pricing_url: "https://www.weather.gov/documentation/services-web-api",
  },
};

const OAUTH_FIRST_APP_IDS = new Set([
  "github",
  "slack",
  "google",
  "gmail",
  "google-drive",
  "google-calendar",
  "google-docs",
  "google-sheets",
  "figma",
  "atlassian",
  "jira",
  "confluence",
  "dropbox",
  "asana",
  "notion",
  "linear",
  "hubspot",
  "salesforce",
]);

function normalizeSlug(app) {
  return String(app?.id || app?.slug || "")
    .trim()
    .toLowerCase();
}

export function resolveManagedPricing(app, provider) {
  return (
    provider?.managed_pricing ||
    app?.managed_pricing ||
    INSTANT_MANAGED_RATES[normalizeSlug(app)] ||
    null
  );
}

export function formatManagedPrice(pricing) {
  if (!pricing || typeof pricing !== "object") return null;
  const raw = Number(pricing.billed_usd_per_unit);
  if (!Number.isFinite(raw) || raw < 0) return null;
  const formatted =
    raw === 0
      ? "$0"
      : raw >= 0.01
        ? `$${raw.toFixed(4).replace(/0+$/, "").replace(/\.$/, "")}`
        : `$${raw.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")}`;
  const unit = String(pricing.unit || "call").trim();
  return `${formatted} / ${unit}`;
}

export function enrichFallbackCatalogApp(app) {
  if (!app || typeof app !== "object") return app;
  const slug = normalizeSlug(app);

  if (Object.hasOwn(INSTANT_MANAGED_RATES, slug)) {
    const rate = app.managed_pricing || INSTANT_MANAGED_RATES[slug];
    const providers = Array.isArray(app.providers) ? app.providers : [];
    const hasManagedProvider = providers.some(
      (p) =>
        p?.credential?.kind === "managed_vendor" ||
        p?.credential?.placement === "managed",
    );
    const managedProviderId = `${app.id || slug}/managed`;
    const nextProviders = hasManagedProvider
      ? providers
      : [
          {
            id: managedProviderId,
            label: "Instant Managed (Future AGI)",
            credential: {
              kind: "managed_vendor",
              placement: "managed",
            },
            managed_pricing: rate,
          },
          ...providers,
        ];
    const existingModes = Array.isArray(app.auth_modes) ? app.auth_modes : [];
    const authModes = [
      ...new Set(["managed_vendor", ...existingModes, "api_key"]),
    ];
    return {
      ...app,
      supports_managed_instant: app.supports_managed_instant ?? true,
      auth_modes: authModes,
      default_auth_mode: app.default_auth_mode || "managed_vendor",
      default_provider: hasManagedProvider
        ? app.default_provider
        : managedProviderId,
      managed_pricing: rate,
      providers: nextProviders,
    };
  }

  if (
    OAUTH_FIRST_APP_IDS.has(slug) &&
    app.supports_platform_oauth === undefined &&
    !Array.isArray(app.auth_modes)
  ) {
    const providers = Array.isArray(app.providers) ? app.providers : [];
    const existingOAuth = providers.find((p) => {
      const kind = p?.credential?.kind;
      return kind === "oauth2" || kind === "mcp_oauth" || kind === "oauth";
    });
    const oauthProviderId = existingOAuth?.id || `${app.id || slug}/oauth`;
    const appLabel = app.name || slug;
    const nextProviders = existingOAuth
      ? providers
      : [
          {
            id: oauthProviderId,
            label: `${appLabel} OAuth`,
            credential: {
              kind: "oauth2",
              mode: "per_user",
              label: `${appLabel} OAuth`,
            },
            connect: {
              served: true,
              modes: ["user", "agent"],
            },
            account_modes: ["user", "agent"],
            ...(providers[0]?.tools ? { tools: providers[0].tools } : {}),
          },
          ...providers,
        ];
    return {
      ...app,
      auth_type: app.auth_type || "oauth2",
      supports_platform_oauth: true,
      auth_modes: ["oauth2", "api_key"],
      default_auth_mode: app.default_auth_mode || "oauth2",
      default_provider: oauthProviderId,
      providers: nextProviders,
    };
  }

  return app;
}
