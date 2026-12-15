/**
 * Connector catalog filtering, OAuth-first ranking, honest dynamic counts,
 * and fast client-side search/pagination helpers.
 */

export const ENDPOINT_UNREACHABLE_REASON = "endpoint_unreachable";

const VERIFIED_TIERS = new Set(["verified", "optimized"]);
const OAUTH_AUTH_KINDS = new Set(["oauth", "oauth2", "mcp_oauth"]);
const MANAGED_AUTH_KINDS = new Set(["managed", "none", "instant"]);

export const UNREACHABLE_CONNECTOR_HOSTS = new Set([
  "admin.cloud-ara.tyk.io",
  "api.acryldata.io",
  "api.acumatica.com",
  "api.ada.cx",
  "api.agiloft.com",
  "api.alation.com",
  "api.anaqua.com",
  "api.anomalo.com",
  "api.appdynamics.com",
  "api.asknicely.com",
  "api.auditboard.com",
  "api.bardeen.ai",
  "api.benchling.com",
  "api.beyondtrustcloud.com",
  "api.blackline.com",
  "api.blueprismcloud.com",
  "api.camunda.io",
  "api.chronosphere.io",
  "api.collibra.com",
  "api.coupahost.com",
  "api.cyberark.com",
  "api.dataiku.com",
  "api.delighted.com",
  "api.docebo.com",
  "api.gainsightcloud.com",
  "api.glean.com",
  "api.gooddata.com",
  "api.humanloop.com",
  "api.icertis.com",
  "api.immuta.com",
  "api.instana.io",
  "api.jitterbit.com",
  "api.kubecost.com",
  "api.lakefs.cloud",
  "moodledemo.net",
  "test.salesforce.com",
]);

export function extractProviderHost(urlTemplate) {
  if (typeof urlTemplate !== "string") return null;
  const raw = urlTemplate.trim();
  const match = raw.match(/^https?:\/\/([^/?#]+)/i);
  if (!match) return null;
  let authority = match[1];
  if (authority.includes("@")) {
    authority = authority.slice(authority.lastIndexOf("@") + 1);
  }
  if (authority.includes("{") || authority.includes("}")) return null;
  const host = authority.split(":")[0].toLowerCase().replace(/\.$/, "");
  return host || null;
}

export function isPlaceholderOrDemoHost(
  host,
  { includeExampleDomain = false } = {},
) {
  const h =
    typeof host === "string"
      ? host.trim().toLowerCase().replace(/\.$/, "")
      : "";
  if (!h || h === "localhost" || /\.(test|invalid|localhost)$/.test(h)) {
    return false;
  }
  if (h === "moodledemo.net" || h.endsWith(".moodledemo.net")) {
    return true;
  }
  return h
    .split(".")
    .some(
      (label) =>
        label === "demo" ||
        label === "sandbox" ||
        (includeExampleDomain && label === "example") ||
        label.startsWith("demo-") ||
        label.startsWith("sandbox-") ||
        label.startsWith("your-"),
    );
}

export function providerHasHostSelector(provider) {
  if (!provider || typeof provider !== "object") return false;
  const parts = [
    ...(Array.isArray(provider.credential?.customer_parts)
      ? provider.credential.customer_parts
      : []),
    ...(Array.isArray(provider.auth?.credentialParts)
      ? provider.auth.credentialParts
      : []),
    ...(Array.isArray(provider.auth?.parts) ? provider.auth.parts : []),
  ];
  return parts.some(
    (part) =>
      part &&
      typeof part === "object" &&
      (part.kind === "host_selector" || part.kind === "host"),
  );
}

function providerAuthKind(provider) {
  if (!provider || typeof provider !== "object") return "";
  return String(
    provider.credential?.kind ||
      provider.auth?.kind ||
      provider.auth_kind ||
      "",
  )
    .trim()
    .toLowerCase();
}

export function isExplicitOAuthSandboxProvider(provider) {
  const id = String(provider?.id || "").toLowerCase();
  return id.includes("sandbox") && OAUTH_AUTH_KINDS.has(providerAuthKind(provider));
}

export function isUnreachableOrPlaceholderUrl(
  urlTemplate,
  { allowSandbox = false, hasHostSelector = false } = {},
) {
  const host = extractProviderHost(urlTemplate);
  if (!host) return false;
  if (UNREACHABLE_CONNECTOR_HOSTS.has(host)) {
    if (allowSandbox && host === "test.salesforce.com") return false;
    return true;
  }
  if (!hasHostSelector && !allowSandbox && isPlaceholderOrDemoHost(host)) {
    return true;
  }
  return false;
}

export function hasUnreachableHost(provider) {
  if (!provider || typeof provider !== "object") return false;
  const allowSandbox = isExplicitOAuthSandboxProvider(provider);
  const hasHostSelector = providerHasHostSelector(provider);
  const candidates = [
    provider.url_template,
    provider.url,
    provider.base_url,
    provider.mcp_url,
  ];
  return candidates.some(
    (url) =>
      Boolean(url) &&
      isUnreachableOrPlaceholderUrl(url, { allowSandbox, hasHostSelector }),
  );
}

export function classifyProviderAuth(provider) {
  const kind = providerAuthKind(provider);
  if (OAUTH_AUTH_KINDS.has(kind)) return "oauth";
  if (MANAGED_AUTH_KINDS.has(kind)) return "managed";
  return "api_key";
}

export function isOAuthFirstProvider(provider) {
  return classifyProviderAuth(provider) === "oauth";
}

export function rankProvidersOAuthFirst(providers) {
  const list = Array.isArray(providers) ? providers : [];
  const authRank = { oauth: 0, managed: 1, api_key: 2 };
  return list
    .map((prov, index) => ({ prov, index }))
    .sort((a, b) => {
      const modeA = authRank[classifyProviderAuth(a.prov)] ?? 2;
      const modeB = authRank[classifyProviderAuth(b.prov)] ?? 2;
      if (modeA !== modeB) return modeA - modeB;
      const tierA = VERIFIED_TIERS.has(String(a.prov?.tier || "").toLowerCase())
        ? 0
        : 1;
      const tierB = VERIFIED_TIERS.has(String(b.prov?.tier || "").toLowerCase())
        ? 0
        : 1;
      if (tierA !== tierB) return tierA - tierB;
      return a.index - b.index;
    })
    .map((item) => item.prov);
}

export function filterAppProviders(app) {
  if (!app || typeof app !== "object") return app;
  const rawProviders = Array.isArray(app.providers) ? app.providers : [];
  const reachable = rawProviders.filter((prov) => !hasUnreachableHost(prov));
  const ranked = rankProvidersOAuthFirst(reachable);

  if (rawProviders.length > 0 && ranked.length === 0) {
    return {
      ...app,
      providers: [],
      status: "coming_soon",
      default_provider: null,
      unavailable_reason: ENDPOINT_UNREACHABLE_REASON,
    };
  }
  return {
    ...app,
    providers: ranked,
    default_provider: ranked[0]?.id ?? app.default_provider ?? null,
    auth_mode: ranked[0] ? classifyProviderAuth(ranked[0]) : "api_key",
  };
}

export function getPrimaryConnectAction(app) {
  const normalized = filterAppProviders(app);
  if (normalized?.status === "coming_soon") {
    return { mode: "unavailable", label: "Unavailable" };
  }
  if (normalized?.auth_mode === "oauth") {
    return { mode: "oauth", label: `Continue with ${normalized.name || "OAuth"}` };
  }
  if (normalized?.auth_mode === "managed") {
    return { mode: "managed", label: "Enable instant connector" };
  }
  return { mode: "api_key", label: "Connect with API key" };
}

export function summarizeCatalogCounts(apps) {
  const list = Array.isArray(apps) ? apps : [];
  let connectable = 0;
  let comingSoon = 0;
  let verified = 0;
  let oauthReady = 0;
  let inlineTools = 0;

  for (const app of list) {
    if (!app) continue;
    const isHeld = String(app.status || "").toLowerCase() === "coming_soon";
    if (isHeld) comingSoon += 1;
    else connectable += 1;

    const providers = Array.isArray(app.providers) ? app.providers : [];
    const primary = providers[0] || null;
    const tier = String(primary?.tier || app.tier || "").toLowerCase();
    if (!isHeld && VERIFIED_TIERS.has(tier)) {
      verified += 1;
    }
    if (!isHeld && primary && isOAuthFirstProvider(primary)) {
      oauthReady += 1;
    }
    for (const entry of providers) {
      if (Array.isArray(entry?.tools)) {
        inlineTools += entry.tools.length;
      }
    }
  }

  return {
    total: list.length,
    connectable,
    comingSoon,
    verified,
    listed: Math.max(0, list.length - verified),
    oauthReady,
    inlineTools,
  };
}

export function searchAndPaginateCatalog(
  apps,
  {
    query = "",
    category = "",
    authMode = "",
    page = 1,
    limit = 48,
    includeUnreachable = false,
  } = {},
) {
  const q = String(query || "").trim().toLowerCase();
  const cat = String(category || "").trim().toLowerCase();
  const modeFilter = String(authMode || "").trim().toLowerCase();
  const safeLimit = Math.max(1, Math.min(Number(limit) || 48, 200));
  const safePage = Math.max(1, Number(page) || 1);

  const filtered = [];
  for (const raw of Array.isArray(apps) ? apps : []) {
    if (!raw || typeof raw !== "object") continue;
    const app = filterAppProviders(raw);
    if (
      !includeUnreachable &&
      app.unavailable_reason === ENDPOINT_UNREACHABLE_REASON
    ) {
      continue;
    }
    if (cat && String(app.category || "").trim().toLowerCase() !== cat) {
      continue;
    }
    if (modeFilter && String(app.auth_mode || "").toLowerCase() !== modeFilter) {
      continue;
    }
    if (q) {
      const haystack = `${app.id || ""} ${app.name || ""} ${app.description || ""} ${app.category || ""}`.toLowerCase();
      if (!haystack.includes(q)) continue;
    }
    filtered.push(app);
  }

  const total = filtered.length;
  const totalPages = total > 0 ? Math.ceil(total / safeLimit) : 1;
  const start = (safePage - 1) * safeLimit;
  const results = filtered.slice(start, start + safeLimit);

  return {
    results,
    count: total,
    page: safePage,
    limit: safeLimit,
    totalPages,
    next: safePage < totalPages ? safePage + 1 : null,
    previous: safePage > 1 ? safePage - 1 : null,
    summary: summarizeCatalogCounts(filtered),
  };
}
