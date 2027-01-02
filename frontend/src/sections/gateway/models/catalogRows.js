// The Models catalog as rows: what each catalog model is (its type and the
// gateway route that serves it), how this organization can reach it (managed
// credit, its own provider key, both, or not at all, with the reason), and
// the price it pays. Prices are USD per 1M tokens.
//
// Managed access follows the gateway: managed models serve chat completions
// only (server/managed_endpoints.go), and the managed resolver takes a model
// its catalog can bill (internal/catalog/catalog.go Sellable): not unpriced,
// and not on a price card too old to bill by. Only qualified inclusive
// routers can be billed without a fixed quote. Inclusive dimensions and
// request fees are never treated as scalar/free token pricing.

import {
  CAPABILITIES,
  availableOnCredits,
  hasOnlyRequestPrice,
  CONTEXT_OPTIONS,
  modelDisplayName,
  vendorLabel,
  vendorSlug,
} from "./catalog";
import { vendorLogo } from "./vendorLogos";
import { hasInclusivePrice } from "./inclusivePricing";
import { MANAGED_MODE_LABEL, OWN_KEY_LABEL } from "../utils/providerLabel";

export const TYPE_OPTIONS = [
  { value: "chat", label: "Chat", endpoint: "/chat/completions" },
  { value: "images", label: "Image", endpoint: "/images/generations" },
  { value: "embeddings", label: "Embeddings", endpoint: "/embeddings" },
  { value: "audio_speech", label: "Speech", endpoint: "/audio/speech" },
  {
    value: "audio_transcriptions",
    label: "Transcription",
    endpoint: "/audio/transcriptions",
  },
  { value: "video", label: "Video", endpoint: "/videos" },
  { value: "rerank", label: "Rerank", endpoint: "/rerank" },
  { value: "decisions", label: "Decision", endpoint: "/decisions" },
];

const TYPE_BY_KEY = Object.fromEntries(TYPE_OPTIONS.map((t) => [t.value, t]));

// The catalog's output modality names for each non-chat endpoint.
const TYPE_BY_OUTPUT = {
  image: "images",
  embeddings: "embeddings",
  speech: "audio_speech",
  transcription: "audio_transcriptions",
  video: "video",
  rerank: "rerank",
  decisions: "decisions",
};

const NOUN = {
  images: "an image model",
  embeddings: "an embeddings model",
  audio_speech: "a speech model",
  audio_transcriptions: "a transcription model",
  rerank: "a rerank model",
  decisions: "a decision model",
};

export const ACCESS = {
  MANAGED: "managed",
  OWN_KEY: "own_key",
  BOTH: "both",
  NONE: "none",
  UNKNOWN: "unknown",
};

// Access names the billing modes a model can be called on, by their one
// name on every screen (utils/providerLabel.js).
export const RETIRED_ACCESS_LABEL = "Retired";
export const NOT_SYNCED_ACCESS_LABEL = "Not synced";
export const NOT_SUPPORTED_ACCESS_LABEL = "Not supported";

export const ACCESS_OPTIONS = [
  { value: ACCESS.MANAGED, label: MANAGED_MODE_LABEL },
  { value: ACCESS.OWN_KEY, label: OWN_KEY_LABEL },
  { value: ACCESS.NONE, label: "Requires API key" },
  { value: ACCESS.UNKNOWN, label: "Access not verified" },
];

export const ACCESS_LABELS = {
  [ACCESS.MANAGED]: MANAGED_MODE_LABEL,
  [ACCESS.OWN_KEY]: OWN_KEY_LABEL,
  [ACCESS.BOTH]: `${MANAGED_MODE_LABEL} + ${OWN_KEY_LABEL.toLowerCase()}`,
  [ACCESS.NONE]: "Requires API key",
  [ACCESS.UNKNOWN]: "Access not verified",
};

// Input price per 1M tokens, as paid. "" is any price.
export const PRICE_OPTIONS = [
  { value: "", label: "Any price" },
  { value: "free", label: "Free" },
  { value: "0.5", label: "Under $0.50 / 1M" },
  { value: "2", label: "Under $2 / 1M" },
  { value: "10", label: "Under $10 / 1M" },
];

const listOf = (value) => (Array.isArray(value) ? value : []);
const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

// Verified release dates (UTC epoch seconds) for canonical frontier & open-weight models
// when a backend omits `created` or supplies only a model identifier.
const CANONICAL_MODEL_RELEASE_DATES = {
  "gpt-5": "2025-08-07",
  "gpt-5-mini": "2025-08-07",
  "gpt-5-nano": "2025-08-07",
  "gpt-5.2": "2025-12-11",
  "gpt-5.2-pro": "2025-12-11",
  "gpt-5.2-codex": "2026-01-14",
  "gpt-4.1": "2025-04-14",
  "gpt-4.1-mini": "2025-04-14",
  "gpt-4.1-nano": "2025-04-14",
  "gpt-4o": "2024-05-13",
  "gpt-4o-mini": "2024-07-18",
  o3: "2025-04-16",
  "o3-mini": "2025-01-31",
  "o4-mini": "2025-04-16",
  "claude-opus-4-5": "2025-11-24",
  "claude-sonnet-4-5": "2025-09-29",
  "claude-haiku-4-5": "2025-10-15",
  "claude-opus-4": "2025-05-22",
  "claude-sonnet-4": "2025-05-22",
  "claude-3-7-sonnet": "2025-02-24",
  "claude-3-5-sonnet": "2024-10-22",
  "claude-3-5-haiku": "2024-11-04",
  "gemini-3-pro": "2025-11-18",
  "gemini-3-flash": "2025-12-17",
  "gemini-2.5-pro": "2025-03-25",
  "gemini-2.5-flash": "2025-04-17",
  "gemini-2.5-flash-lite": "2025-06-17",
  "gemini-2.0-flash": "2025-02-05",
  "deepseek-v4.1-flash-1017": "2026-10-17",
  "deepseek-v4.1-flash": "2026-09-10",
  "deepseek-v3.2": "2025-12-01",
  "deepseek-r1": "2025-01-20",
  "deepseek-v3": "2024-12-26",
  "deepseek-chat": "2025-03-24",
  "deepseek-reasoner": "2025-05-28",
  "grok-4": "2025-07-09",
  "grok-3": "2025-02-17",
  "grok-3-mini": "2025-04-09",
  "llama-4-maverick": "2025-04-05",
  "llama-4-scout": "2025-04-05",
  "llama-3.3-70b-instruct": "2024-12-06",
  "qwen3-235b-a22b": "2025-04-29",
  "qwen3-32b": "2025-04-29",
  "qwen-2.5-72b-instruct": "2024-09-19",
  "mistral-large-latest": "2025-12-02",
  "mistral-medium-3": "2025-05-07",
  "mistral-small-3.1": "2025-03-17",
  "codestral-latest": "2025-07-30",
  "command-a": "2025-03-13",
  "sonar-pro": "2025-01-21",
  "sonar-reasoning-pro": "2025-01-29",
};

function parseReleaseEpoch(value) {
  if (isNumber(value) && value > 0) {
    return value > 1e11 ? Math.floor(value / 1000) : value;
  }
  if (typeof value === "string" && value.trim()) {
    const num = Number(value);
    if (Number.isFinite(num) && num > 0) {
      return num > 1e11 ? Math.floor(num / 1000) : num;
    }
    const ms = Date.parse(value);
    if (Number.isFinite(ms) && ms > 0) {
      return Math.floor(ms / 1000);
    }
  }
  return null;
}

function resolveModelReleased(m) {
  const explicitDate = parseReleaseEpoch(m.release_date ?? m.released_at);
  if (explicitDate) return explicitDate;
  const created = parseReleaseEpoch(m.created);
  if (created) return created;
  const rawId = String(m.id || m.canonical_slug || m.model_id || "").toLowerCase();
  const bareId = rawId.includes("/") ? rawId.slice(rawId.indexOf("/") + 1) : rawId;
  const iso = CANONICAL_MODEL_RELEASE_DATES[bareId] || CANONICAL_MODEL_RELEASE_DATES[rawId];
  if (iso) return parseReleaseEpoch(iso);
  const slugDate = /(202[3-9])[-.]?(0[1-9]|1[0-2])[-.]?(0[1-9]|[12]\d|3[01])/.exec(
    String(m.canonical_slug || m.id || ""),
  );
  if (slugDate) {
    return parseReleaseEpoch(`${slugDate[1]}-${slugDate[2]}-${slugDate[3]}`);
  }
  return null;
}

const NOT_REPORTED = "__not_reported__";
export const validMetadataFacet = (value) =>
  typeof value === "string" && (value === NOT_REPORTED || /^[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}$/.test(value));
const METADATA_FACETS = [
  { key: "parameters", field: "supported_parameters", label: "Supported parameters" },
  { key: "inputModalities", field: "input_modalities", label: "Input modalities" },
];
const reportedValues = (model, field) => listOf(model?.[field])
  .filter((value) => value !== NOT_REPORTED && validMetadataFacet(value));
const metadataMatches = (model, field, selected) => {
  const reported = reportedValues(model, field);
  return listOf(selected).every((value) => value === NOT_REPORTED
    ? !reported.length
    : reported.includes(value));
};

// A catalog's endpoint type when it sends one. Without it, a model that takes
// a prompt and answers in text is a chat model, whatever else it outputs (a
// chat model may also return images or audio): the gateway types a catalog
// model as image generation only when it outputs images and no text
// (internal/catalog/modelinfo.go ModelInfo). Only a model that writes no text
// takes its type from what it outputs.
export function modelType(model) {
  if (TYPE_BY_KEY[model?.endpoint_type]) return model.endpoint_type;
  const outputs = listOf(model?.output_modalities);
  if (!outputs.length || outputs.includes("text")) return "chat";
  for (const out of outputs) {
    if (TYPE_BY_OUTPUT[out]) return TYPE_BY_OUTPUT[out];
  }
  return "chat";
}

export const typeLabel = (type) => TYPE_BY_KEY[type]?.label || "Chat";
export const typeEndpoint = (type) =>
  TYPE_BY_KEY[type]?.endpoint || "/chat/completions";

// Whether managed credits can buy the model, and if not, why. `now` (ms) is
// the moment an expiration date is judged at.
export function managedVerdict(model, { now = Date.now() } = {}) {
  // The gateway refuses a model from its expiration date on (410), judged in
  // UTC as the gateway does (routing/eligibility/rules_catalog.go). Check this
  // before non-chat/unpriced/blocked returns so expired models always report
  // Retired with the retired explanation.
  const expires = Date.parse(model?.expiration_date || "");
  if (Number.isFinite(expires) && now >= expires) {
    return {
      sold: false,
      retired: true,
      reason: `This model was retired on ${model.expiration_date}, so the gateway refuses it.`,
    };
  }
  const type = modelType(model);
  if (type === "video") {
    return {
      sold: false,
      unsupported: true,
      reason:
        "This gateway does not serve video generation, so the model cannot be called through it.",
    };
  }
  if (type !== "chat") {
    return {
      sold: false,
      reason: `This is ${NOUN[type]}. Future AGI credits pay for chat models only.`,
    };
  }
  if (!availableOnCredits(model)) {
    const reason = model?.unpriced
      ? "unpriced"
      : model?.stale_price
        ? "price out of date"
        : model?.dynamic_price
          ? "priced per request"
          : "blocked";
    return {
      sold: false,
      reason:
        model?.state === "blocked" && model?.state_reason
          ? model.state_reason
          : `Not available on Future AGI credits: ${reason}. Use your own provider key.`,
    };
  }
  if (model?.managed_allowed === false) {
    return {
      sold: false,
      reason:
        "The gateway does not offer this model on your model usage balance. Use your own key.",
    };
  }
  const hasTokenListPrice =
    (isNumber(model?.input_per_mtok) && isNumber(model?.output_per_mtok)) ||
    (isNumber(model?.billed_input_per_mtok) &&
      isNumber(model?.billed_output_per_mtok));
  if (!hasInclusivePrice(model) && !hasTokenListPrice) {
    return {
      sold: false,
      reason:
        "The catalog has no fixed price for this model; use your own provider key.",
    };
  }
  return { sold: true, reason: "" };
}

const providerLabel = (p) => p?.display_name || p?.name || p?.id || "";

// Routers list models by their full catalog id ("anthropic/claude-..."), so
// what they serve is known although no catalog vendor has their name.
const ROUTER_PROVIDERS = new Set([
  "openrouter",
  "vercel",
  "vercel-ai-gateway",
  "api-route",
]);

const listedModelName = (entry) => {
  if (typeof entry === "string") return entry.trim();
  return String(entry?.id ?? entry?.name ?? entry?.model ?? "").trim();
};

// Catalog models the org's own providers serve: a provider whose id is a
// catalog vendor ("openai") serves "<vendor>/<model>" for each model it
// lists, and a router the catalog ids it lists. A provider with any other id
// is not matched: the console does not guess which catalog model its model
// names mean. A router's model is sent with the provider's id in front, so
// the gateway uses the org's own key and not the usage balance.
export function ownKeyRoutes(providers, catalogModels) {
  const ids = new Set(listOf(catalogModels).map((m) => m.id));
  const vendors = new Set(listOf(catalogModels).map((m) => m.vendor));
  const routes = new Map();
  listOf(providers).forEach((p) => {
    const pid = String(p?.id || p?.name || "");
    const isVendor = vendors.has(pid);
    const isRouter = ROUTER_PROVIDERS.has(pid.toLowerCase());
    if (!isVendor && !isRouter) return;
    listOf(p.models).forEach((entry) => {
      const m = listedModelName(entry);
      const byVendor = isVendor && ids.has(`${pid}/${m}`);
      if (!byVendor && !(isRouter && m.includes("/") && ids.has(m))) return;
      const id = byVendor ? `${pid}/${m}` : m;
      const list = routes.get(id) || [];
      list.push({
        providerId: pid,
        providerName: providerLabel(p),
        sendAs: byVendor ? m : `${pid}/${m}`,
        pushed: p.pushed !== false,
        statusReason: p.pushed === false ? String(p.status_reason || "") : "",
      });
      routes.set(id, list);
    });
  });
  return routes;
}

// { deprecated, date } for a model that is deprecated or has a retirement
// date; null otherwise.
export function retirement(model) {
  const fromReason = /^expires:(\d{4}-\d{2}-\d{2})$/.exec(
    String(model?.state_reason || ""),
  )?.[1];
  const date = model?.expiration_date || fromReason || null;
  const deprecated = model?.state === "deprecated";
  if (!deprecated && !date) return null;
  return { deprecated, date };
}

function accessOf(sold, own, providerAccessState) {
  // Retained routes are useful facts, not authorization after a failed read.
  // Managed eligibility is independently known and must not disappear with it.
  if (providerAccessState !== "ready")
    return sold ? ACCESS.MANAGED : ACCESS.UNKNOWN;
  if (sold && own) return ACCESS.BOTH;
  if (sold) return ACCESS.MANAGED;
  if (own) return ACCESS.OWN_KEY;
  return ACCESS.NONE;
}

const tokenPrice = (m) =>
  [m.input_per_mtok, m.billed_input_per_mtok].find(isNumber) ?? Infinity;

// One entry per model id. Two catalog sources can list the same model; the
// one the balance can pay for wins, then the cheaper one, then the first
// source by name. Every source stays findable in catalogProviders.
function foldSources(models, { now } = {}) {
  const byId = new Map();
  models.forEach((m) => {
    const group = byId.get(m.id);
    if (group) group.push(m);
    else byId.set(m.id, [m]);
  });
  return [...byId.values()].map((group) => {
    const catalogProviders = [
      ...new Set(group.map((m) => m.provider).filter(Boolean)),
    ];
    if (group.length === 1) return { model: group[0], catalogProviders };
    const [best] = group
      .map((m) => ({ m, sold: managedVerdict(m, { now }).sold }))
      .sort((a, b) => {
        if (a.sold !== b.sold) return a.sold ? -1 : 1;
        const [pa, pb] = [tokenPrice(a.m), tokenPrice(b.m)];
        if (pa !== pb) return pa < pb ? -1 : 1;
        return String(a.m.provider || "").localeCompare(
          String(b.m.provider || ""),
        );
      });
    return { model: best.m, catalogProviders };
  });
}

export function buildCatalogRows(
  models,
  { providers, managedStatus, logos, now, providerAccessState = "ready" } = {},
) {
  const list = listOf(models);
  const own = ownKeyRoutes(providers, list);
  const offered = managedStatus?.available !== false;
  const managedEnabled = managedStatus?.enabled !== false;
  return foldSources(list, { now }).map(({ model: m, catalogProviders }) => {
    const rawVerdict = offered
      ? managedVerdict(m, { now })
      : {
          sold: false,
          reason:
            "This deployment does not offer Future AGI models; add your own provider key to call it.",
        };
    const verdict =
      rawVerdict.sold && !managedEnabled
        ? {
            sold: false,
            reason:
              "Model usage balance is off for this organization. Use your own provider key or ask your gateway administrator to enable it.",
          }
        : rawVerdict;
    const ownRoutes = own.get(m.id) || [];
    const ownCallable = ownRoutes.some((r) => r.pushed !== false);
    const access = accessOf(
      verdict.sold,
      ownCallable,
      providerAccessState,
    );
    const type = modelType(m);
    const inclusivePricing = verdict.sold && hasInclusivePrice(m);
    return {
      id: m.id,
      rowKey: m.id,
      catalogProviders,
      model: m,
      name: modelDisplayName(m),
      // "~perplexity" files under Perplexity, one vendor in the filter.
      vendor: vendorSlug(m.vendor),
      vendorName: vendorLabel(m.vendor),
      vendorLogo: vendorLogo(m.vendor, logos),
      type,
      typeLabel: typeLabel(type),
      // Wave-1 detail recovery recognizes a cold unresolved read via NONE
      // plus the provider query's pending/error state. Keep that sentinel;
      // providerAccessState and accessLabel still distinguish it from absence.
      access:
        access === ACCESS.UNKNOWN && !Array.isArray(providers)
          ? ACCESS.NONE
          : access,
      providerAccessState,
      // Facets can keep a previously matched route visible during a failed
      // refresh, while the label and usable-first sort reflect unknown access.
      lastKnownAccess: Array.isArray(providers)
        ? accessOf(verdict.sold, ownCallable, "ready")
        : undefined,
      offered,
      onCredits: verdict.sold,
      accessLabel:
        access === ACCESS.NONE
          ? verdict.retired
            ? RETIRED_ACCESS_LABEL
            : verdict.unsupported
              ? NOT_SUPPORTED_ACCESS_LABEL
              : !ownCallable && ownRoutes.length
                ? NOT_SYNCED_ACCESS_LABEL
                : ACCESS_LABELS[ACCESS.NONE]
          : ACCESS_LABELS[access],
      accessReason:
        providerAccessState !== "ready"
          ? "Own-provider access is not verified. Try the provider read again before using an own-key route."
          : verdict.retired || verdict.unsupported
            ? verdict.reason
            : !ownCallable && ownRoutes.length
              ? "Your provider is not synced to the gateway. Review it under Providers."
              : verdict.sold
                ? ""
                : verdict.reason,
      managedOn: verdict.sold,
      ownRoutes,
      // Inclusive dimensions do not have a scalar token price. Null keeps
      // them out of Free/under-$X facets and price sorting; never use the
      // serializer's legacy zero token fields as a quote for paid generation.
      inclusivePricing,
      input: (() => {
        if (!verdict.sold || inclusivePricing || hasOnlyRequestPrice(m)) {
          return null;
        }
        if (isNumber(m.input_per_mtok)) return m.input_per_mtok;
        if (isNumber(m.billed_input_per_mtok)) return m.billed_input_per_mtok;
        return null;
      })(),
      output: (() => {
        if (!verdict.sold || inclusivePricing || hasOnlyRequestPrice(m)) {
          return null;
        }
        if (isNumber(m.output_per_mtok)) return m.output_per_mtok;
        if (isNumber(m.billed_output_per_mtok)) return m.billed_output_per_mtok;
        return null;
      })(),
      requestPrice:
        verdict.sold && !inclusivePricing && hasOnlyRequestPrice(m)
          ? m.prices.request
          : null,
      context: isNumber(m.context_length) ? m.context_length : null,
      maxOutput: isNumber(m.max_output_tokens) ? m.max_output_tokens : null,
      released: resolveModelReleased(m),
      retirement: retirement(m),
      capabilities: CAPABILITIES.filter((c) => c.test(m)).map((c) => c.key),
    };
  });
}

const reachesManaged = (a) => a === ACCESS.MANAGED || a === ACCESS.BOTH;
const reachesOwnKey = (a) => a === ACCESS.OWN_KEY || a === ACCESS.BOTH;

function priceMatches(row, price) {
  if (!price) return true;
  if (!isNumber(row.input)) return false;
  if (price === "free")
    return row.requestPrice == null && row.input === 0 && row.output === 0;
  return row.input < Number(price);
}

function accessMatches(row, access) {
  if (!access) return true;
  const currentAccess =
    row.access === ACCESS.NONE && (row.providerAccessState ?? "ready") !== "ready"
      ? ACCESS.UNKNOWN
      : row.access;
  if (access === ACCESS.UNKNOWN) return currentAccess === ACCESS.UNKNOWN;
  const knownAccess = row.lastKnownAccess ?? currentAccess;
  if (access === ACCESS.MANAGED) return reachesManaged(knownAccess);
  if (access === ACCESS.OWN_KEY) return reachesOwnKey(knownAccess);
  return knownAccess === access;
}

// A facet's value: any of a list (a checkbox group), or one value.
const anyOf = (value) => (Array.isArray(value) ? value : value ? [value] : []);

/**
 * The rows the filters keep. Type, vendor and access take one value or a
 * list (any of them); price and context one value; capabilities all of a
 * list; search every word.
 */
export function filterRows(rows, filters = {}) {
  const terms = String(filters.search || "")
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean);
  const caps = CAPABILITIES.filter((c) =>
    listOf(filters.capabilities).includes(c.key),
  );
  const minContext = Number(filters.minContext) || 0;
  const types = anyOf(filters.type);
  const vendors = anyOf(filters.vendor);
  const access = anyOf(filters.access);
  return listOf(rows).filter((r) => {
    if (types.length && !types.includes(r.type)) return false;
    if (vendors.length && !vendors.includes(r.vendor)) return false;
    if (access.length && !access.some((a) => accessMatches(r, a))) return false;
    if (!priceMatches(r, filters.price)) return false;
    if (minContext && !((r.context || 0) >= minContext)) return false;
    if (caps.some((c) => !c.test(r.model))) return false;
    if (METADATA_FACETS.some(({ key, field }) => !metadataMatches(r.model, field, filters[key]))) return false;
    if (terms.length) {
      const haystack = [
        r.id,
        r.name,
        r.vendor,
        r.vendorName,
        r.typeLabel,
        ...listOf(r.catalogProviders),
        ...listOf(r.ownRoutes).map((o) => `${o.providerId} ${o.providerName}`),
      ]
        .join(" ")
        .toLowerCase();
      if (!terms.every((t) => haystack.includes(t))) return false;
    }
    return true;
  });
}

// AG Grid comparator for a price column: rows with no price stay last
// whichever way the column is sorted.
export function comparePaidPrice(a, b, _nodeA, _nodeB, isDescending) {
  const pa = isNumber(a);
  const pb = isNumber(b);
  if (pa && pb) return a - b;
  if (!pa && !pb) return 0;
  const last = isDescending ? -1 : 1;
  return pa ? -last : last;
}

// Same idea for context and other numeric columns.
export const compareNumberLast = comparePaidPrice;

// Filter options with counts, for the Type and Provider selects.
export function countBy(rows, key) {
  const counts = new Map();
  listOf(rows).forEach((r) =>
    counts.set(r[key], (counts.get(r[key]) || 0) + 1),
  );
  return counts;
}

// Catalog descriptions are markdown; the page shows them as plain text.
export function plainDescription(text) {
  return String(text || "")
    .replace(/\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/`([^`]+)`/g, "$1");
}

// ---------------------------------------------------------------------------
// Facets (the catalog's filter panel, OpenRouter-style): each option counts
// the rows it would show with every other facet applied, so the counts of
// one group never shrink as its own options are ticked.
// ---------------------------------------------------------------------------

const countWith = (rows, filters, patch) =>
  filterRows(rows, { ...filters, ...patch }).length;

/**
 * The facet groups for the rows and filters: { key, label, multiple,
 * options: [{ value, label, count, logo? }] }. Type and vendor list only
 * values some row has; the vendors busiest first.
 */
export function catalogFacets(rows, filters = {}) {
  const all = listOf(rows);
  const typeCounts = countBy(all, "type");
  const vendorCounts = countBy(all, "vendor");
  const vendorRow = new Map(all.map((r) => [r.vendor, r]));
  const caps = listOf(filters.capabilities);
  return [
    {
      key: "type",
      label: "Type",
      multiple: true,
      options: TYPE_OPTIONS.filter((t) => typeCounts.get(t.value)).map((t) => ({
        value: t.value,
        label: t.label,
        count: countWith(all, filters, { type: [t.value] }),
      })),
    },
    {
      key: "vendor",
      label: "Provider",
      multiple: true,
      options: [...vendorCounts.keys()]
        .map((v) => ({
          value: v,
          label: vendorRow.get(v)?.vendorName || v,
          logo: vendorRow.get(v)?.vendorLogo || "",
          total: vendorCounts.get(v),
          count: countWith(all, filters, { vendor: [v] }),
        }))
        .sort((a, b) => b.total - a.total || a.label.localeCompare(b.label)),
    },
    {
      key: "access",
      label: "Access",
      multiple: true,
      options: ACCESS_OPTIONS.map((a) => ({
        value: a.value,
        label: a.label,
        count: countWith(all, filters, { access: [a.value] }),
      })),
    },
    {
      key: "price",
      label: "Price",
      multiple: false,
      options: PRICE_OPTIONS.map((p) => ({
        value: p.value,
        label: p.label,
        count: countWith(all, filters, { price: p.value }),
      })),
    },
    {
      key: "minContext",
      label: "Context",
      multiple: false,
      options: CONTEXT_OPTIONS.map((c) => ({
        value: c.value,
        label: c.label,
        count: countWith(all, filters, { minContext: c.value }),
      })),
    },
    ...METADATA_FACETS.map(({ key, field, label }) => {
      const selected = listOf(filters[key]);
      const values = [...new Set([
        ...all.flatMap((row) => reportedValues(row.model, field)),
        ...selected.filter(validMetadataFacet),
      ])].filter((value) => value !== NOT_REPORTED).sort();
      values.push(NOT_REPORTED);
      return {
        key,
        label,
        multiple: true,
        every: true,
        searchable: true,
        description: "Matches all selected facts. Not reported is not a claim of support.",
        options: values.map((value) => ({
          value,
          label: value === NOT_REPORTED ? "Not reported" : value,
          count: countWith(all, filters, {
            [key]: selected.includes(value) ? selected : [...selected, value],
          }),
        })),
      };
    }),
    {
      key: "capabilities",
      label: "Capabilities",
      multiple: true,
      every: true,
      options: CAPABILITIES.map((c) => ({
        value: c.key,
        label: c.label,
        description: c.description,
        count: countWith(all, filters, {
          capabilities: caps.includes(c.key) ? caps : [...caps, c.key],
        }),
      })),
    },
  ];
}
