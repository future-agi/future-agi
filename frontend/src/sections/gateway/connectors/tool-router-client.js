// Client-side inverted-index BM25-IDF Dynamic Tool Router and Virtual MCP
// bundle config builder over catalog-listed connector tool schemas (excluding
// audited unreachable, demo, and placeholder hosts).

import {
  PARITY_APP_TOOLS as APP_TOOLS,
  CATALOG_PARITY_STATS,
  MCP_REMOTE_CONNECTORS,
} from "./parity-tools-catalog.generated";
import {
  gatewayEndpoint,
  reachableGatewayUrl,
} from "../utils/gatewayEndpoint";
import { PLACEHOLDER_BASE_URL } from "../utils/snippetBaseUrl";
import { isUnreachableOrPlaceholderUrl } from "./unreachable-hosts";

// Apps whose catalog provider declares a customer host_selector (e.g. Shopify,
// Okta, Auth0, Jira, Confluence, Elasticsearch, Ghost, Metabase, WooCommerce,
// and self-hosted/tenant-scoped REST apps), so their baseUrl is customer-bound
// (OME-1436 / OME-1686). Additional host-selector apps loaded dynamically from
// the live catalog API can also be registered via registerCatalogHostSelectors.
const HOST_SELECTOR_CONNECTORS = new Set([
  "activecampaign",
  "akeneo",
  "auth0",
  "backstage-spotify",
  "confluence",
  "elasticsearch",
  "finix",
  "ghost-cms",
  "harbor-registry",
  "jira",
  "mailgun",
  "marqeta",
  "metabase",
  "moodle-lms",
  "okta",
  "orthanc-dicom",
  "prometheus-api",
  "saleor",
  "shopify",
  "weaviate",
  "woocommerce",
]);

export function registerCatalogHostSelectors(apps) {
  if (!Array.isArray(apps)) return;
  let changed = false;
  for (const app of apps) {
    const slug = app?.id;
    if (!slug || HOST_SELECTOR_CONNECTORS.has(slug)) continue;
    const hasSelector =
      Array.isArray(app.providers) &&
      app.providers.some((p) => {
        const parts = p?.credential?.customer_parts || p?.auth?.credentialParts || [];
        return Array.isArray(parts) && parts.some((pt) => pt?.kind === "host_selector" || pt?.kind === "host");
      });
    if (hasSelector) {
      HOST_SELECTOR_CONNECTORS.add(slug);
      changed = true;
    }
  }
  if (changed) {
    cachedIndex = null;
  }
}

// The 80 vendor_mcp-only catalog apps that have no REST runtime provider in
// catalog.json: never offer fabricated REST tools for them in the router
// (OME-1433). Their live tools come dynamically from their vendor MCP servers.
export const UNSERVED_REST_TOOL_CONNECTORS = new Set([
  "airtable", "amplitude", "asana", "ashby", "bitbucket", "box", "brex",
  "buildkite", "calendly", "chargebee", "circleci", "clickhouse", "clickup",
  "cloudflare", "contentful", "customer-io", "databricks", "datadog", "deel",
  "deepgram", "digitalocean", "docusign", "dropbox", "elevenlabs", "exa",
  "figma", "firecrawl", "freshdesk", "front", "github", "gitlab",
  "google-analytics", "google-bigquery", "greenhouse", "gusto", "help-scout",
  "hubspot", "hugging-face", "intercom", "launchdarkly", "linear", "mailchimp",
  "mercury", "mistral-ai", "mixpanel", "monday-com", "netlify", "notion",
  "paddle", "pagerduty", "paypal", "perplexity", "pinecone", "pipedrive",
  "posthog", "qdrant", "ramp", "replicate", "resend", "salesforce", "sentry",
  "slack", "snowflake", "square", "stripe", "supabase", "tavily", "todoist",
  "trello", "typeform", "vanta", "vercel", "webflow", "whatsapp-business",
  "wise", "wordpress-com", "x-twitter", "xero", "zendesk", "zoom",
]);

function isReachableToolConnector(slug, tools) {
  if (HOST_SELECTOR_CONNECTORS.has(slug)) return true;
  const baseUrl = Array.isArray(tools) ? tools[0]?.baseUrl : null;
  return !isUnreachableOrPlaceholderUrl(baseUrl, {
    hasHostSelector: false,
  });
}

function isReachableMcpConnector(record) {
  return !isUnreachableOrPlaceholderUrl(record?.mcpEndpoint);
}

const STOPWORDS = new Set([
  "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
  "in", "into", "is", "it", "of", "on", "or", "that", "the", "this",
  "to", "via", "with", "my", "our", "your", "please", "can", "you",
]);
const BM25_K1 = 1.5;
const BM25_B = 0.75;
const APPROX_TOKENS_PER_TOOL = 148;
const ROUTER_META_TOOLS_TOKENS = 420;

function tokenize(text) {
  if (!text) return [];
  const raw = String(text).toLowerCase().match(/[a-z0-9]+/g) || [];
  const out = [];
  for (const tok of raw) {
    if (tok.length >= 2 && !STOPWORDS.has(tok)) {
      out.push(tok);
      if (tok.length > 4 && tok.endsWith("s") && !tok.endsWith("ss")) {
        out.push(tok.slice(0, -1));
      }
    }
  }
  return out;
}

let cachedIndex = null;

function buildIndex() {
  if (cachedIndex) return cachedIndex;
  const docs = [];
  const postings = new Map();
  const docLengths = [];
  const reachableToolConnectors = new Set();
  let excludedToolConnectors = 0;
  let unservedRestConnectors = 0;
  let excludedTools = 0;

  for (const [slug, tools] of Object.entries(APP_TOOLS)) {
    if (UNSERVED_REST_TOOL_CONNECTORS.has(slug)) {
      unservedRestConnectors += 1;
      excludedTools += Array.isArray(tools) ? tools.length : 0;
      continue;
    }
    if (!isReachableToolConnector(slug, tools)) {
      excludedToolConnectors += 1;
      excludedTools += Array.isArray(tools) ? tools.length : 0;
      continue;
    }
    reachableToolConnectors.add(slug);
    const slugTokens = tokenize(slug.replace(/-/g, " "));
    for (const tool of tools) {
      const idx = docs.length;
      const fullName = `${slug}__${tool.name}`;
      docs.push({
        idx,
        fullName,
        connector: slug,
        name: tool.name,
        title: tool.title || tool.name,
        description: tool.description || "",
        method: tool.method || "POST",
        path: tool.path || "/",
        readOnly: Boolean(tool.readOnly),
        destructive: Boolean(tool.destructive),
        idempotent: Boolean(tool.idempotent),
        posture: tool.posture || "ask",
      });

      const tfMap = new Map();
      const addWeighted = (tokens, weight) => {
        for (const t of tokens) {
          tfMap.set(t, (tfMap.get(t) || 0) + weight);
        }
      };
      addWeighted(slugTokens, 2.8);
      addWeighted(tokenize(tool.name.replace(/_/g, " ")), 3.2);
      addWeighted(tokenize(tool.title || ""), 2.2);
      addWeighted(tokenize(tool.description || ""), 1.2);

      let dl = 0;
      for (const [tok, tf] of tfMap.entries()) {
        dl += tf;
        let list = postings.get(tok);
        if (!list) {
          list = [];
          postings.set(tok, list);
        }
        list.push([idx, tf]);
      }
      docLengths.push(dl || 1);
    }
  }

  let reachableMcpCount = unservedRestConnectors;
  let excludedMcpCount = 0;
  for (const record of Object.values(MCP_REMOTE_CONNECTORS || {})) {
    if (isReachableMcpConnector(record)) reachableMcpCount += 1;
    else excludedMcpCount += 1;
  }

  const nDocs = docs.length || 1;
  const avgDl = docLengths.reduce((a, b) => a + b, 0) / nDocs;
  const idf = new Map();
  for (const [tok, list] of postings.entries()) {
    const df = list.length;
    idf.set(tok, Math.log(1 + (nDocs - df + 0.5) / (df + 0.5)));
  }

  cachedIndex = {
    docs,
    postings,
    idf,
    docLengths,
    avgDl,
    scoreBuf: new Float64Array(docs.length),
    slugSpaced: docs.map((d) => d.connector.replace(/-/g, " ")),
    toolSpaced: docs.map((d) => d.name.replace(/_/g, " ")),
    totalCatalogTokens: docs.length * APPROX_TOKENS_PER_TOOL,
    reachableToolConnectors,
    indexedConnectorCount: reachableToolConnectors.size,
    reachableMcpCount,
    unservedRestConnectorCount: unservedRestConnectors,
    excludedConnectorCount: excludedToolConnectors + excludedMcpCount,
    excludedToolCount: excludedTools,
  };
  return cachedIndex;
}

export function getToolRouterStats() {
  const index = buildIndex();
  return {
    indexedConnectorCount: index.indexedConnectorCount,
    reachableMcpCount: index.reachableMcpCount,
    unservedRestConnectorCount: index.unservedRestConnectorCount,
    connectorCount: index.indexedConnectorCount + index.reachableMcpCount,
    catalogListedConnectorCount:
      CATALOG_PARITY_STATS.listedConnectorCount ??
      CATALOG_PARITY_STATS.connectorCount,
    verifiedConnectorCount: CATALOG_PARITY_STATS.verifiedConnectorCount ?? 0,
    toolCount: index.docs.length,
    catalogInlineToolCount:
      CATALOG_PARITY_STATS.catalogInlineToolCount ??
      CATALOG_PARITY_STATS.toolCount,
    excludedConnectorCount: index.excludedConnectorCount,
    excludedToolCount: index.excludedToolCount,
  };
}

export function routeCatalogTools(
  query,
  { topK = 8, readOnlyOnly = false, allowedConnectors = null } = {},
) {
  const started = typeof performance !== "undefined" ? performance.now() : Date.now();
  const index = buildIndex();
  const qTokens = Array.from(new Set(tokenize(query)));
  const qTokenSet = new Set(qTokens);
  const scores = index.scoreBuf;
  const touched = [];

  for (const qtok of qTokens) {
    const plist = index.postings.get(qtok);
    if (plist) {
      const termIdf = index.idf.get(qtok) || 0;
      for (let i = 0; i < plist.length; i += 1) {
        const [docIdx, tf] = plist[i];
        const dl = index.docLengths[docIdx];
        const denom = tf + BM25_K1 * (1 - BM25_B + BM25_B * (dl / index.avgDl));
        if (scores[docIdx] === 0) touched.push(docIdx);
        scores[docIdx] += termIdf * ((tf * (BM25_K1 + 1)) / denom);
      }
    } else if (qtok.length >= 4) {
      for (const [term, termList] of index.postings.entries()) {
        if (term.startsWith(qtok)) {
          const termIdf = (index.idf.get(term) || 0) * 0.75;
          for (let i = 0; i < termList.length; i += 1) {
            const [docIdx, tf] = termList[i];
            const dl = index.docLengths[docIdx];
            const denom = tf + BM25_K1 * (1 - BM25_B + BM25_B * (dl / index.avgDl));
            if (scores[docIdx] === 0) touched.push(docIdx);
            scores[docIdx] += termIdf * ((tf * (BM25_K1 + 1)) / denom);
          }
        }
      }
    }
  }

  const allowedSet =
    Array.isArray(allowedConnectors) && allowedConnectors.length > 0
      ? new Set(allowedConnectors)
      : null;

  const qLower = String(query || "").toLowerCase();
  const scored = [];
  for (let i = 0; i < touched.length; i += 1) {
    const docIdx = touched[i];
    const baseScore = scores[docIdx];
    scores[docIdx] = 0;
    const doc = index.docs[docIdx];
    if (readOnlyOnly && !doc.readOnly) continue;
    if (allowedSet && !allowedSet.has(doc.connector)) continue;
    let score = baseScore;
    const slugSpaced = index.slugSpaced[docIdx];
    const toolSpaced = index.toolSpaced[docIdx];
    if (qLower.includes(doc.connector) || qLower.includes(slugSpaced)) {
      const toolWords = toolSpaced.split(" ");
      if (toolWords.some((w) => qTokenSet.has(w))) {
        score += 14.0;
      } else {
        score += 2.0;
      }
    }
    if (qLower.includes(toolSpaced)) {
      score += 6.0;
    }
    scored.push({ idx: docIdx, score });
  }
  scored.sort(
    (a, b) =>
      b.score - a.score ||
      index.docs[a.idx].fullName.localeCompare(index.docs[b.idx].fullName),
  );

  const k = Math.max(1, Math.min(Number(topK) || 8, 25));
  const matches = scored.slice(0, k).map(({ idx, score }) => ({
    ...index.docs[idx],
    score: Number(score.toFixed(4)),
  }));
  const routedTokens = matches.length * APPROX_TOKENS_PER_TOOL;
  const tokenReductionPct =
    index.totalCatalogTokens > 0
      ? Number(((1 - routedTokens / index.totalCatalogTokens) * 100).toFixed(2))
      : 0;
  const elapsedMs = Number(
    (
      (typeof performance !== "undefined" ? performance.now() : Date.now()) -
      started
    ).toFixed(2),
  );

  return {
    query,
    matches,
    latencyMs: elapsedMs,
    connectorCount: index.indexedConnectorCount + index.reachableMcpCount,
    indexedConnectorCount: index.indexedConnectorCount,
    reachableMcpCount: index.reachableMcpCount,
    unservedRestConnectorCount: index.unservedRestConnectorCount,
    catalogListedConnectorCount:
      CATALOG_PARITY_STATS.listedConnectorCount ??
      CATALOG_PARITY_STATS.connectorCount,
    verifiedConnectorCount: CATALOG_PARITY_STATS.verifiedConnectorCount ?? 0,
    toolCount: index.docs.length,
    catalogInlineToolCount:
      CATALOG_PARITY_STATS.catalogInlineToolCount ??
      CATALOG_PARITY_STATS.toolCount,
    excludedConnectorCount: index.excludedConnectorCount,
    excludedToolCount: index.excludedToolCount,
    totalCatalogTokens: index.totalCatalogTokens,
    routedTokens,
    tokenReductionPct,
  };
}

export function slugifyBundleName(name) {
  const cleaned = String(name || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^[^a-z0-9]+|[-_]+$/g, "")
    .slice(0, 48);
  return cleaned.length >= 2 ? cleaned : "enterprise-agent-bundle";
}

function resolveVirtualMcpOrigin({
  baseUrl,
  gatewayUrl,
  hosted,
  deploymentModeConfirmed,
}) {
  const rawBase =
    typeof baseUrl === "string"
      ? baseUrl
      : typeof baseUrl?.url === "string"
        ? baseUrl.url
        : typeof gatewayUrl === "string"
          ? gatewayUrl
          : "";
  const resolved =
    deploymentModeConfirmed || typeof hosted === "boolean"
      ? gatewayEndpoint(rawBase, { hosted, deploymentModeConfirmed }).url
      : reachableGatewayUrl(rawBase) || PLACEHOLDER_BASE_URL;
  return (resolved || PLACEHOLDER_BASE_URL)
    .trim()
    .replace(/\/+$/, "")
    .replace(/\/v1$/i, "")
    .replace(/\/mcp(?:\/virtual|\/v\/[^/]+)?$/i, "");
}

export function buildVirtualMcpBundlePlan({
  bundleName = "enterprise-agent-bundle",
  connectors = ["aws-s3", "aws-lambda", "twilio", "future-agi-traceai"],
  mode = "router",
  requireApprovalForWrite = true,
  baseUrl,
  gatewayUrl,
  hosted,
  deploymentModeConfirmed = false,
  virtualServerId,
  savedSlug,
  savedEndpointPath,
  allowDynamicConnectors = false,
  connectorToolCounts = null,
  virtualServersEnabled = true,
  fullCatalogTokens: fullCatalogTokensOverride = null,
}) {
  const index = buildIndex();
  const uniqueConnectors = Array.from(
    new Set(
      (connectors || [])
        .map((id) => String(id || "").trim())
        .filter((id) => {
          if (!id) return false;
          if (allowDynamicConnectors) return true;
          return (
            (Object.hasOwn(APP_TOOLS, id) &&
              index.reachableToolConnectors.has(id)) ||
            UNSERVED_REST_TOOL_CONNECTORS.has(id) ||
            Object.hasOwn(MCP_REMOTE_CONNECTORS || {}, id)
          );
        }),
    ),
  );
  const liveCountOf = (id) => {
    if (!connectorToolCounts) return null;
    const raw =
      connectorToolCounts instanceof Map
        ? connectorToolCounts.get(id)
        : connectorToolCounts[id];
    return Number.isFinite(raw) && raw > 0 ? Number(raw) : null;
  };
  let totalTools = 0;
  let dynamicConnectorCount = 0;
  for (const id of uniqueConnectors) {
    const liveCount = liveCountOf(id);
    if (liveCount !== null) {
      totalTools += liveCount;
    } else if (
      index.reachableToolConnectors.has(id) &&
      (APP_TOOLS[id]?.length || 0) > 0
    ) {
      totalTools += APP_TOOLS[id].length;
    } else {
      dynamicConnectorCount += 1;
    }
  }
  const hasSelectedConnectors = uniqueConnectors.length > 0;
  const hasDynamicTools = dynamicConnectorCount > 0;
  const liveDiscoveredTokens = !hasDynamicTools
    ? totalTools * APPROX_TOKENS_PER_TOOL
    : 0;
  const fullCatalogTokens =
    Number.isFinite(fullCatalogTokensOverride) && fullCatalogTokensOverride > 0
      ? Number(fullCatalogTokensOverride)
      : Math.max(index.totalCatalogTokens, liveDiscoveredTokens);
  const exposedTools = mode === "router" ? 3 : totalTools;
  const exposedToolsKnown =
    hasSelectedConnectors && (mode === "router" || !hasDynamicTools);
  const directToolsLabel = !hasSelectedConnectors
    ? "Direct tools (select connectors)"
    : totalTools > 0 && hasDynamicTools
      ? `Direct tools (${totalTools}+ schemas, plus runtime-discovered)`
      : hasDynamicTools
        ? "Direct tools (discovered at runtime)"
        : `Direct tools (${totalTools} ${totalTools === 1 ? "schema" : "schemas"})`;
  const exposedToolsLabel = !hasSelectedConnectors
    ? "Select connectors"
    : mode === "router"
      ? "3 router meta-tools"
      : totalTools > 0 && hasDynamicTools
        ? `${totalTools}+ schemas (plus runtime-discovered)`
        : hasDynamicTools
          ? "Discovered at runtime"
          : `${totalTools} ${totalTools === 1 ? "schema" : "schemas"}`;
  const tokenSavingsKnown =
    hasSelectedConnectors &&
    (mode === "router" || !hasDynamicTools) &&
    fullCatalogTokens > 0;
  const exposedTokens = !tokenSavingsKnown
    ? null
    : mode === "router"
      ? ROUTER_META_TOOLS_TOKENS
      : exposedTools * APPROX_TOKENS_PER_TOOL;
  const tokenSavingsPct = !tokenSavingsKnown
    ? null
    : Number(
        Math.max(0, (1 - exposedTokens / fullCatalogTokens) * 100).toFixed(2),
      );
  const tokenSavingsLabel =
    tokenSavingsPct === null
      ? "Unknown until discovery"
      : `${tokenSavingsPct}%`;

  const origin = resolveVirtualMcpOrigin({
    baseUrl,
    gatewayUrl,
    hosted,
    deploymentModeConfirmed,
  });
  const slug = slugifyBundleName(savedSlug || virtualServerId || bundleName);
  const saved = Boolean(savedSlug || virtualServerId || savedEndpointPath);
  const enforced = virtualServersEnabled !== false;
  const writeApprovalEnabled = Boolean(requireApprovalForWrite);
  const enforcementNotice = enforced
    ? null
    : "Virtual MCP servers are disabled on this deployment (virtual_servers: false). Connector scoping and write-approval settings shown here are preview-only and are not enforced.";
  // Always target the scoped /mcp/v/<slug> virtual server endpoint (honoring
  // backend-returned endpointPath verbatim when saved) so the gateway enforces
  // chosen connectors and write-approval policy.
  const normalizedPath =
    typeof savedEndpointPath === "string" && savedEndpointPath.startsWith("/")
      ? savedEndpointPath
      : `/mcp/v/${encodeURIComponent(slug)}`;
  const endpoint = `${origin}${normalizedPath}`;
  const mcpConfig = {
    mcpServers: {
      [slug]: {
        url: endpoint,
        transport: "streamable-http",
        headers: {
          Authorization: "Bearer ${AGENTCC_API_KEY}",
        },
      },
    },
  };
  const savePayload = {
    slug,
    name: bundleName,
    connectors: uniqueConnectors,
    mode,
    require_approval_for_write: writeApprovalEnabled,
    approval_policy: {
      mode: writeApprovalEnabled ? "writes" : "none",
    },
  };

  return {
    bundleName,
    slug,
    saved,
    enforced,
    virtualServersEnabled: enforced,
    enforcementNotice,
    mode,
    connectors: uniqueConnectors,
    requireApprovalForWrite: writeApprovalEnabled,
    writeApprovalEnforced: enforced && writeApprovalEnabled,
    totalTools,
    dynamicConnectorCount,
    hasDynamicTools,
    directToolsLabel,
    exposedTools,
    exposedToolsKnown,
    exposedToolsLabel,
    exposedTokens,
    tokenSavingsKnown,
    fullCatalogTokens,
    tokenSavingsPct,
    tokenSavingsLabel,
    endpoint,
    savePayload,
    mcpConfigJson: JSON.stringify(mcpConfig, null, 2),
  };
}
