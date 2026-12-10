// Client-side inverted-index BM25-IDF Dynamic Tool Router and Virtual MCP
// bundle config builder over catalog-listed connector tool schemas (excluding
// audited unreachable, demo, and placeholder hosts).

import {
  PARITY_APP_TOOLS as APP_TOOLS,
  CATALOG_PARITY_STATS,
  MCP_REMOTE_CONNECTORS,
} from "./parity-tools-catalog.generated";
import { isUnreachableOrPlaceholderUrl } from "./unreachable-hosts";

// Apps whose catalog provider declares a customer host_selector (e.g. Shopify's
// X-Shopify-Shop-URL), so their example baseUrl placeholder is customer-bound.
const HOST_SELECTOR_CONNECTORS = new Set(["shopify"]);

function isReachableToolConnector(slug, tools) {
  const baseUrl = Array.isArray(tools) ? tools[0]?.baseUrl : null;
  return !isUnreachableOrPlaceholderUrl(baseUrl, {
    hasHostSelector: HOST_SELECTOR_CONNECTORS.has(slug),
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
  let excludedTools = 0;

  for (const [slug, tools] of Object.entries(APP_TOOLS)) {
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

  let reachableMcpCount = 0;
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

export function buildVirtualMcpBundlePlan({
  bundleName = "enterprise-workspace",
  connectors = ["github", "slack", "linear", "stripe"],
  mode = "router",
  requireApprovalForWrite = true,
  baseUrl,
  gatewayUrl,
  virtualServerId,
}) {
  const index = buildIndex();
  const uniqueConnectors = Array.from(
    new Set(
      (connectors || []).filter(
        (id) =>
          Object.hasOwn(APP_TOOLS, id) &&
          index.reachableToolConnectors.has(id),
      ),
    ),
  );
  const totalTools = uniqueConnectors.reduce(
    (sum, id) => sum + (APP_TOOLS[id]?.length || 0),
    0,
  );
  const fullCatalogTokens = index.totalCatalogTokens;
  const exposedTools = mode === "router" ? 3 : totalTools;
  const exposedTokens =
    mode === "router"
      ? ROUTER_META_TOOLS_TOKENS
      : totalTools * APPROX_TOKENS_PER_TOOL;
  const tokenSavingsPct =
    fullCatalogTokens > 0
      ? Number(((1 - exposedTokens / fullCatalogTokens) * 100).toFixed(2))
      : 0;

  const rawBase =
    typeof baseUrl === "string"
      ? baseUrl
      : typeof baseUrl?.url === "string"
        ? baseUrl.url
        : typeof gatewayUrl === "string"
          ? gatewayUrl
          : "";
  const origin = (rawBase.trim() || "https://YOUR_GATEWAY_URL")
    .replace(/\/+$/, "")
    .replace(/\/v1$/i, "")
    .replace(/\/mcp(?:\/virtual)?$/i, "");
  const endpoint = virtualServerId
    ? `${origin}/mcp/v/${encodeURIComponent(virtualServerId)}`
    : `${origin}/mcp`;
  const mcpConfig = {
    mcpServers: {
      [bundleName]: {
        url: endpoint,
        transport: "streamable-http",
        headers: {
          Authorization: "Bearer ${AGENTCC_API_KEY}",
        },
        metadata: {
          mode,
          connectors: uniqueConnectors,
          requireApprovalForWrite,
        },
      },
    },
  };

  return {
    bundleName,
    mode,
    connectors: uniqueConnectors,
    totalTools,
    exposedTools,
    exposedTokens,
    fullCatalogTokens,
    tokenSavingsPct,
    endpoint,
    mcpConfigJson: JSON.stringify(mcpConfig, null, 2),
  };
}
