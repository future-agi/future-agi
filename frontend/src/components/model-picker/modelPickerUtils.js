import { providerDisplayName } from "src/utils/providerDisplayName";
import {
  CREDENTIAL_MODE,
  PAYER,
  PAYER_LABEL,
  getModelEligibility,
} from "src/sections/develop-detail/Common/modelAccess";
import { normalizeProviderKey } from "src/components/provider-logo";

export const ALL_PROVIDER_CHIP = "all";
export const FUTURE_AGI_PROVIDER_CHIP = "future_agi";
export const DECISION_PROVIDER_CHIP = "decision_models";

// Internal auto-upgrade model that must never appear in any user-facing picker.
const HIDDEN_INTERNAL_MODELS = new Set(["turing_large_xl"]);

const PROVIDER_SORT_PRIORITY = [
  "future_agi",
  "decision_models",
  "openai",
  "anthropic",
  "google",
  "xai",
  "deepseek",
  "mistral",
  "groq",
  "meta",
  "qwen",
  "openrouter",
  "bedrock",
  "azure",
  "vertex_ai",
  "cohere",
  "perplexity",
  "together_ai",
  "fireworks_ai",
];

const PROVIDER_FRIENDLY_LABELS = {
  future_agi: "Future AGI",
  decision_models: "Decision models",
  google: "Google",
  gemini: "Google",
  vertex_ai: "Vertex AI",
  bedrock: "Bedrock",
  azure: "Azure",
  openai: "OpenAI",
  anthropic: "Anthropic",
  xai: "xAI",
  deepseek: "DeepSeek",
  mistral: "Mistral",
  groq: "Groq",
  openrouter: "OpenRouter",
  meta: "Meta",
  qwen: "Qwen",
  cohere: "Cohere",
  perplexity: "Perplexity",
  together_ai: "Together AI",
  fireworks_ai: "Fireworks",
  huggingface: "Hugging Face",
  custom: "Custom",
};

export function getOptionModelName(option) {
  if (!option) return "";
  if (typeof option === "string") return option;
  return (
    option.model_name ??
    option.modelName ??
    option.id ??
    option.name ??
    option.value ??
    ""
  );
}

export function getOptionProviderRaw(option) {
  if (!option || typeof option !== "object") return "";
  const raw = option.providers ?? option.provider ?? option.vendor ?? "";
  return Array.isArray(raw) ? raw[0] ?? "" : String(raw || "");
}

export function getOptionProviderSlug(option) {
  const raw = getOptionProviderRaw(option);
  const key = normalizeProviderKey(raw);
  if (key === "gemini") return "google";
  if (key === "x_ai") return "xai";
  if (
    key === "mistralai" ||
    key === "mistral_ai" ||
    key === "codestral" ||
    key === "text_completion_codestral"
  ) {
    return "mistral";
  }
  if (key === "text_completion_openai") return "openai";
  if (key === "azure_ai" || key === "microsoft") return "azure";
  if (key === "aws" || key === "amazon") return "bedrock";
  if (key === "together") return "together_ai";
  if (key === "fireworks" || key.startsWith("fireworks_ai"))
    return "fireworks_ai";
  if (key === "cohere_chat") return "cohere";
  if (key === "hugging_face") return "huggingface";
  if (key === "meta_llama" || key === "llama") return "meta";
  if (key === "dashscope" || key === "alibaba") return "qwen";
  if (key.startsWith("vertex_ai") || key === "vertex") return "vertex_ai";
  // White-label any managed vendor aliases to Future AGI
  if (
    key === "vercel" ||
    key === "vercel_managed" ||
    key === "vercel_ai_gateway" ||
    key === "futureagi" ||
    key === "fagi" ||
    key === "turing"
  ) {
    return "future_agi";
  }
  return key || "other";
}

export function getProviderChipLabel(slug, rawFallback = "") {
  if (!slug || slug === ALL_PROVIDER_CHIP) return "All";
  if (Object.hasOwn(PROVIDER_FRIENDLY_LABELS, slug)) {
    return PROVIDER_FRIENDLY_LABELS[slug];
  }
  const friendly = providerDisplayName(rawFallback || slug);
  return friendly || slug;
}

export function isHiddenInternalModel(option) {
  const name = getOptionModelName(option).trim().toLowerCase();
  return HIDDEN_INTERNAL_MODELS.has(name);
}

export function isTuringCatalogModel(option) {
  const name = getOptionModelName(option).trim().toLowerCase();
  const provider = getOptionProviderRaw(option).trim().toLowerCase();
  return provider === "turing" || name.startsWith("turing_");
}

/**
 * Filter raw model list items for picker display:
 * - ALWAYS removes `turing_large_xl` (internal multimodal auto-upgrade only).
 * - In chat / non-eval mode (default), removes all `turing_*` / `providers === "turing"`
 *   unless `allowTuringModels` is explicitly true.
 */
export function filterCatalogModels(
  models,
  { allowTuringModels = false, excludeModels } = {},
) {
  const excluded =
    excludeModels instanceof Set
      ? excludeModels
      : new Set(Array.isArray(excludeModels) ? excludeModels : []);

  return (Array.isArray(models) ? models : []).filter((item) => {
    if (!item || item.value === "no") return false;
    if (isHiddenInternalModel(item)) return false;
    const name = getOptionModelName(item);
    if (excluded.has(name)) return false;
    if (!allowTuringModels && isTuringCatalogModel(item)) return false;
    return true;
  });
}

/**
 * Build ordered inline provider filter chips from a list of model items.
 */
export function buildProviderChips(
  models,
  {
    includeFutureAgi = false,
    futureAgiCount = 0,
    includeDecisionModels = false,
    decisionModelsCount = 0,
  } = {},
) {
  const counts = new Map();
  const rawNames = new Map();

  (Array.isArray(models) ? models : []).forEach((item) => {
    const slug = getOptionProviderSlug(item);
    counts.set(slug, (counts.get(slug) || 0) + 1);
    if (!rawNames.has(slug)) {
      rawNames.set(slug, getOptionProviderRaw(item));
    }
  });

  const providerEntries = Array.from(counts.entries()).map(([slug, count]) => ({
    id: slug,
    label: getProviderChipLabel(slug, rawNames.get(slug)),
    provider: slug === "other" ? "" : slug,
    count,
  }));

  providerEntries.sort((a, b) => {
    const pa = PROVIDER_SORT_PRIORITY.indexOf(a.id);
    const pb = PROVIDER_SORT_PRIORITY.indexOf(b.id);
    if (pa !== -1 && pb !== -1) return pa - pb;
    if (pa !== -1) return -1;
    if (pb !== -1) return 1;
    return a.label.localeCompare(b.label);
  });

  const chips = [];
  if (includeFutureAgi && futureAgiCount > 0) {
    chips.push({
      id: FUTURE_AGI_PROVIDER_CHIP,
      label: "Future AGI",
      provider: "future_agi",
      count: futureAgiCount,
    });
  }
  if (includeDecisionModels && decisionModelsCount > 0) {
    chips.push({
      id: DECISION_PROVIDER_CHIP,
      label: "Decision models",
      provider: "",
      icon: "solar:checklist-minimalistic-linear",
      count: decisionModelsCount,
    });
  }

  const seenIds = new Set(chips.map((c) => c.id));
  providerEntries.forEach((entry) => {
    if (!seenIds.has(entry.id)) {
      seenIds.add(entry.id);
      chips.push(entry);
    }
  });

  if (chips.length <= 1) return [];

  const totalCount =
    (includeFutureAgi ? futureAgiCount : 0) +
    (includeDecisionModels ? decisionModelsCount : 0) +
    (Array.isArray(models) ? models.length : 0);

  return [
    {
      id: ALL_PROVIDER_CHIP,
      label: "All",
      provider: "",
      count: totalCount,
    },
    ...chips,
  ];
}

export function filterModelsByQueryAndProvider(
  models,
  { search = "", activeProvider = ALL_PROVIDER_CHIP } = {},
) {
  const q = String(search || "").trim().toLowerCase();
  return (Array.isArray(models) ? models : []).filter((item) => {
    if (
      activeProvider &&
      activeProvider !== ALL_PROVIDER_CHIP &&
      getOptionProviderSlug(item) !== activeProvider
    ) {
      return false;
    }
    if (!q) return true;
    const name = getOptionModelName(item).toLowerCase();
    const display = String(item.label || item.displayName || "").toLowerCase();
    const rawProv = getOptionProviderRaw(item).toLowerCase();
    const friendlyProv = getProviderChipLabel(
      getOptionProviderSlug(item),
      rawProv,
    ).toLowerCase();
    return (
      name.includes(q) ||
      display.includes(q) ||
      rawProv.includes(q) ||
      friendlyProv.includes(q)
    );
  });
}

export function resolveOptionBadge(option) {
  const fallbackAvail = option?.isAvailable ?? option?.is_available ?? true;
  const eligibility = getModelEligibility(option, fallbackAvail);
  if (eligibility.mode === CREDENTIAL_MODE.MANAGED && eligibility.selectable) {
    return {
      kind: "managed",
      label: eligibility.payerLabel || PAYER_LABEL[PAYER.FUTURE_AGI_CREDITS],
      role: "info",
    };
  }
  return null;
}

export function handleUnifiedMenuKeyDown(event, onClose) {
  if (event.key === "Escape") {
    event.preventDefault();
    onClose?.();
    return;
  }
  if (event.key === "Tab") {
    event.preventDefault();
    onClose?.();
    return;
  }
  const inInput = event.target?.matches?.("input, textarea");
  if (
    !["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key) ||
    (inInput && ["Home", "End"].includes(event.key))
  ) {
    return;
  }

  const items = Array.from(
    event.currentTarget.querySelectorAll(
      '[role="menuitem"]:not([aria-disabled="true"])',
    ),
  );
  if (!items.length) return;
  event.preventDefault();
  const current = event.target.closest?.('[role="menuitem"]');
  const index = current ? items.indexOf(current) : -1;
  let nextIndex;
  if (event.key === "Home") nextIndex = 0;
  else if (event.key === "End") nextIndex = items.length - 1;
  else if (event.key === "ArrowDown") {
    nextIndex = index === -1 ? 0 : (index + 1) % items.length;
  } else {
    nextIndex = index <= 0 ? items.length - 1 : index - 1;
  }
  items[nextIndex]?.focus();
}
