// A model page for a model the catalog has no row for, that the
// organization's own providers serve: on a deployment that offers no managed
// models (it has no catalog), or one whose catalog does not list the model.
//
// The page's id is "<provider>/<model>" (modelLinks.js). The gateway routes
// that id to the org's provider of that id, in any case, when that provider
// lists <model> (or the whole id), ahead of any other provider that lists the
// whole id as its own model name (agentcc-gateway server/handlers.go
// orgPrefixProvider). So the page calls the model by its id, which reaches
// that provider. Only when no provider of that id serves it does a provider
// that lists the whole id as it is take it.

import { OWN_KEY_LABEL } from "../utils/providerLabel";
import { ACCESS } from "./catalogRows";

const listOf = (value) => (Array.isArray(value) ? value : []);
const providerLabel = (p) => p?.display_name || p?.name || p?.id || "";

export function listedModelId(entry) {
  if (typeof entry === "string") return entry.trim();
  if (entry && typeof entry === "object") {
    const raw = entry.id ?? entry.name ?? entry.model;
    return typeof raw === "string" ? raw.trim() : "";
  }
  return "";
}

// Whether a provider of id `providerId` that lists `listed` serves `id`.
function serves(providerId, listed, id) {
  const modelId = listedModelId(listed);
  if (!modelId) return false;
  if (modelId === id) return true;
  const at = id.indexOf("/");
  return (
    at > 0 &&
    id.slice(0, at).toLowerCase() === providerId.toLowerCase() &&
    modelId === id.slice(at + 1)
  );
}

/**
 * The org providers that serve `id`, as model routes: { providerId,
 * providerName, sendAs: the id, listedAs: the model the provider lists,
 * pushed: whether the gateway has the provider, statusReason }.
 */
export function orgServedRoutes(providers, id) {
  if (typeof id !== "string" || !id) return [];
  return listOf(providers).flatMap((p) => {
    const providerId = String(p?.id || p?.name || "");
    if (!providerId) return [];
    const matched = listOf(p.models).find((m) => serves(providerId, m, id));
    const listed = listedModelId(matched);
    if (!listed) return [];
    return [
      {
        providerId,
        providerName: providerLabel(p),
        sendAs: id,
        listedAs: listed,
        pushed: p.pushed !== false,
        statusReason: p.pushed === false ? String(p.status_reason || "") : "",
      },
    ];
  });
}

/**
 * The model page id for `model` as the org provider `providerId` lists it:
 * "<provider>/<model>", which the gateway routes to that provider. Null when
 * no org provider serves that id, so a link built from it always opens a
 * page with a route and Try it.
 */
export function orgModelPageId(providers, providerId, model) {
  const modelId = listedModelId(model);
  if (!providerId || !modelId) return null;
  const id = `${providerId}/${modelId}`;
  return orgServedRoutes(providers, id).length ? id : null;
}

function nonNegativeNumber(value) {
  if (typeof value === "number" && Number.isFinite(value) && value >= 0) {
    return value;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    if (Number.isFinite(parsed) && parsed >= 0) return parsed;
  }
  return null;
}

function perTokenToPerMillion(value) {
  const perToken = nonNegativeNumber(value);
  if (perToken === null) return null;
  return Number((perToken * 1_000_000).toPrecision(12));
}

/**
 * Extract scalar USD-per-1M-token pricing and token limits reported by the
 * gateway `/v1/models` entry, when present.
 */
export function extractGatewayModelPricing(gatewayModel) {
  if (!gatewayModel || typeof gatewayModel !== "object") {
    return { input: null, output: null, context: null, maxOutput: null };
  }
  const pricing =
    gatewayModel.pricing && typeof gatewayModel.pricing === "object"
      ? gatewayModel.pricing
      : null;
  const input =
    nonNegativeNumber(gatewayModel.input_per_mtok) ??
    nonNegativeNumber(gatewayModel.billed_input_per_mtok) ??
    nonNegativeNumber(pricing?.input_per_m_tokens) ??
    nonNegativeNumber(pricing?.input_per_million) ??
    nonNegativeNumber(pricing?.input) ??
    perTokenToPerMillion(gatewayModel.input_cost_per_token) ??
    perTokenToPerMillion(pricing?.prompt);
  const output =
    nonNegativeNumber(gatewayModel.output_per_mtok) ??
    nonNegativeNumber(gatewayModel.billed_output_per_mtok) ??
    nonNegativeNumber(pricing?.output_per_m_tokens) ??
    nonNegativeNumber(pricing?.output_per_million) ??
    nonNegativeNumber(pricing?.output) ??
    perTokenToPerMillion(gatewayModel.output_cost_per_token) ??
    perTokenToPerMillion(pricing?.completion);
  const context =
    nonNegativeNumber(gatewayModel.context_length) ??
    nonNegativeNumber(gatewayModel.max_input_tokens);
  const maxOutput = nonNegativeNumber(gatewayModel.max_output_tokens);
  return { input, output, context, maxOutput };
}

/**
 * The model page's row (catalogRows.js buildCatalogRows' shape) for `id`
 * when an org provider serves it; null when none does. Preserves pricing and
 * token limits reported by the gateway `/v1/models` payload when provided.
 */
export function orgServedRow(id, providers, gatewayModel = null) {
  const ownRoutes = orgServedRoutes(providers, id);
  if (!ownRoutes.length) return null;
  const at = id.indexOf("/");
  const callable = ownRoutes.some((r) => r.pushed !== false);
  const reported = extractGatewayModelPricing(gatewayModel);
  const modelRecord =
    gatewayModel && typeof gatewayModel === "object"
      ? { ...gatewayModel, id }
      : { id };
  return {
    id,
    model: modelRecord,
    name: at > 0 ? id.slice(at + 1) : id,
    vendor: "",
    vendorName: ownRoutes.map((r) => r.providerName).join(", "),
    vendorLogo: "",
    // A configured model ID says nothing about its supported request kinds.
    // Consumers must use uncatalogued to disclose unknown capabilities.
    type: "unknown",
    typeLabel: "Not reported",
    access: callable ? ACCESS.OWN_KEY : ACCESS.NONE,
    accessLabel: callable ? OWN_KEY_LABEL : "Not callable",
    accessReason: callable ? "" : "This provider is not synced to the gateway. Review it under Providers.",
    managedOn: false,
    ownRoutes,
    input: reported.input,
    output: reported.output,
    context: reported.context,
    maxOutput: reported.maxOutput,
    released: null,
    retirement: null,
    capabilities: [],
    uncatalogued: true,
  };
}

/**
 * Find the gateway `/v1/models` entry matching page `id`, considering any
 * provider-local listing id (`route.listedAs`) and `owned_by`.
 */
export function findGatewayModel(gatewayModels, id, providers = []) {
  const entries = listOf(gatewayModels).filter((m) => m && typeof m === "object" && m.id);
  if (!entries.length || typeof id !== "string" || !id) return null;

  const routes = orgServedRoutes(providers, id);
  for (const route of routes) {
    const provider = route.providerId.toLowerCase();
    const byOwnerAndListed = entries.find(
      (m) =>
        (m.id === id || m.id === route.listedAs) &&
        m.owned_by &&
        String(m.owned_by).toLowerCase() === provider,
    );
    if (byOwnerAndListed) return byOwnerAndListed;
  }

  for (const route of routes) {
    const byUnownedListed = entries.find(
      (m) => (m.id === id || m.id === route.listedAs) && !m.owned_by,
    );
    if (byUnownedListed) return byUnownedListed;
  }

  const routeProviders = new Set(routes.map((r) => r.providerId.toLowerCase()));
  const ownerMatchesRoutes = (entry) => {
    if (!routeProviders.size || !entry.owned_by) return true;
    return routeProviders.has(String(entry.owned_by).toLowerCase());
  };

  const exact = entries.find((m) => m.id === id && ownerMatchesRoutes(m));
  if (exact) return exact;

  const lowerId = id.toLowerCase();
  const at = id.indexOf("/");
  const bare = at > 0 ? id.slice(at + 1) : "";
  const owner = at > 0 ? id.slice(0, at).toLowerCase() : "";
  return (
    entries.find((m) => {
      if (!ownerMatchesRoutes(m)) return false;
      const mid = String(m.id);
      if (mid.toLowerCase() === lowerId) return true;
      return Boolean(
        bare &&
          mid === bare &&
          m.owned_by &&
          String(m.owned_by).toLowerCase() === owner,
      );
    }) || null
  );
}

/**
 * Unique org-served model rows across `providers`, enriched with gateway pricing.
 */
export function orgServedRows(providers, gatewayModels = []) {
  const seen = new Set();
  const rows = [];
  for (const provider of listOf(providers)) {
    const providerId = String(provider?.id || provider?.name || "");
    if (!providerId) continue;
    for (const model of listOf(provider.models)) {
      const pageId = orgModelPageId(providers, providerId, model);
      if (!pageId || seen.has(pageId)) continue;
      seen.add(pageId);
      const gm = findGatewayModel(gatewayModels, pageId, providers);
      const built = orgServedRow(pageId, providers, gm);
      if (built) rows.push(built);
    }
  }
  return rows;
}
