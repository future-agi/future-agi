/**
 * Client-side reasoning_effort capability helpers mirroring backend #18566
 * (futureagi/agentic_eval/core/utils/reasoning_capabilities.py).
 *
 * Always prefers backend-emitted `supports_reasoning` / `reasoning_levels`
 * from `/model-hub/api/models_list/` or Gateway catalog `supported_parameters`
 * when present, falling back to an exact row-for-row mirror of #18566.
 */

export const REASONING_EFFORT_LEVELS = Object.freeze([
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
]);

export const REASONING_EFFORT_SET = new Set(REASONING_EFFORT_LEVELS);

export const REASONING_LEVEL_META = Object.freeze({
  auto: {
    label: "Auto",
    shortLabel: "Auto",
    menuLabel: "Auto (Default)",
    description: "Use the model's default reasoning behavior",
  },
  none: {
    label: "None",
    shortLabel: "None",
    menuLabel: "None",
    description: "Disable explicit reasoning",
  },
  minimal: {
    label: "Minimal",
    shortLabel: "Min",
    menuLabel: "Minimal",
    description: "Minimal reasoning tokens",
  },
  low: {
    label: "Low",
    shortLabel: "Low",
    menuLabel: "Low",
    description: "Faster responses, light reasoning",
  },
  medium: {
    label: "Medium",
    shortLabel: "Med",
    menuLabel: "Medium",
    description: "Balanced reasoning and latency",
  },
  high: {
    label: "High",
    shortLabel: "High",
    menuLabel: "High",
    description: "Deeper reasoning for harder tasks",
  },
  xhigh: {
    label: "Extra High",
    shortLabel: "XHigh",
    menuLabel: "Extra High",
    description: "Extended deep reasoning",
  },
  max: {
    label: "Max",
    shortLabel: "Max",
    menuLabel: "Max",
    description: "Maximum available reasoning budget",
  },
});

// Exact port of #18566 _GEMINI_THINKING_LEVELS (order matters: specific before short).
const GEMINI_THINKING_LEVELS = [
  ["gemini-4-carbon", ["low", "medium", "high"]],
  ["gemini-4-argon", ["low", "medium", "high"]],
  ["gemini-4-neon", ["low", "medium", "high", "xhigh"]],
  ["gemini-4-hydrogen", ["low", "medium", "high", "xhigh"]],
  ["gemini-helium", ["minimal", "low", "medium", "high", "xhigh"]],
  ["gemini-3.8-flash", ["low", "medium", "high"]],
  ["gemini-3.7-flash", ["low", "medium", "high"]],
  ["gemini-3.6-flash", ["minimal", "low", "medium", "high"]],
  ["gemini-3.5-flash-lite", ["minimal", "low", "medium", "high"]],
  ["gemini-3.5-flash", ["minimal", "low", "medium", "high"]],
  ["gemini-3.1-pro", ["low", "medium", "high"]],
  ["gemini-3.1-flash-lite", ["minimal", "low", "medium", "high"]],
  ["gemini-3-flash", ["minimal", "low", "medium", "high"]],
  ["gemini-3-pro", ["low", "high"]],
  ["gemini-2.5-pro", ["low", "medium", "high"]],
  ["gemini-2.5-flash-lite", ["none", "minimal", "low", "medium", "high"]],
  ["gemini-2.5-flash", ["none", "minimal", "low", "medium", "high"]],
];

// Exact port of #18566 regexes.
const MISTRAL_WITHOUT_REASONING_RE =
  /(codestral|devstral|ministral|pixtral|voxtral)|^open-|^mistral-(tiny|nemo|saba|embed|7b)|^mixtral|^mistral-(small|medium|large)-(2[0-5]\d\d|3-[0-2](-2[0-5]\d\d)?)$|^mistral-large-3$/i;

const MISTRAL_WITH_REASONING_RE =
  /^(magistral|mistral-small-(4|2[6-9]\d\d)|mistral-medium-(3[.-]5|[4-9])|mistral-large-([4-9]|2[6-9]\d\d)|mistral-[5-9])/i;

const CLAUDE_SPLIT_RE = /[-./:@]+/;

const NON_CHAT_MODALITY_RE =
  /(^|\/|-)(whisper|tts|transcribe|embed|embedding|rerank|dall-e|imagen|imagegeneration|moderation|guard|scribe|aura|voxtral|pixtral)(-|$|\/|\d)|(-image|-tts|-audio|-realtime|nano-banana|search-api)(-[0-9]+|$)/i;

const OPENAI_O_SERIES_RE = /^(o1|o3|o4)(-(mini|pro))?(-\d{4}-\d{2}-\d{2})?$/;
const OPENAI_GPT5_RE = /^gpt-5(?:\.(\d+))?(?:-(.+))?$/;
const OPENAI_GPT6_RE = /^gpt-6(?:\.(\d+))?(?:-(.+))?$/;
const PRO_SUFFIX_RE = /(?:^|-)pro(?:-|$)/;
const GROK_4_STD_RE = /^grok-4\.[3-6](?:[-.]|$)/;
const GROK_4_XHIGH_RE = /^grok-4\.[7-9](?:[-.]|$)/;

const NON_CHAT_MODES = new Set([
  "embedding",
  "image_generation",
  "audio_transcription",
  "audio_speech",
  "stt",
  "tts",
  "audio",
  "rerank",
  "moderation",
  "completion",
]);

const MISTRAL_PREFIXES = [
  "mistral",
  "magistral",
  "codestral",
  "devstral",
  "ministral",
  "pixtral",
  "voxtral",
  "mixtral",
];

const REGION_PREFIXES = ["us.", "eu.", "apac.", "global."];
const VENDOR_PREFIXES = [
  "anthropic.",
  "mistral.",
  "deepseek.",
  "openai.",
  "google.",
  "meta.",
  "amazon.",
  "cohere.",
  "qwen.",
];

export function parseReasoningEffort(value) {
  if (typeof value !== "string") return null;
  const cleaned = value.trim().toLowerCase();
  if (!cleaned || cleaned === "auto" || cleaned === "default") return null;
  return REASONING_EFFORT_SET.has(cleaned) ? cleaned : null;
}

export function normalizeReasoningLevels(levels) {
  if (!Array.isArray(levels)) return [];
  const seen = new Set();
  const out = [];
  levels.forEach((lvl) => {
    const parsed = parseReasoningEffort(lvl);
    if (parsed && !seen.has(parsed)) {
      seen.add(parsed);
      out.push(parsed);
    }
  });
  return out;
}

export function sanitizeReasoningEffort(value, supportedLevels) {
  const parsed = parseReasoningEffort(value);
  if (!parsed) return null;
  const levels = normalizeReasoningLevels(supportedLevels);
  if (levels.length === 0) return null;
  return levels.includes(parsed) ? parsed : null;
}

export function reasoningLevelLabel(value, { compact = false } = {}) {
  const parsed = parseReasoningEffort(value);
  if (!parsed) {
    return compact ? "Auto" : "Thinking: Auto";
  }
  const meta = REASONING_LEVEL_META[parsed];
  const display = compact ? meta?.shortLabel || parsed : meta?.label || parsed;
  return compact ? display : `Thinking: ${display}`;
}

function stripModelPrefixes(modelName) {
  let lower = String(modelName || "").trim().toLowerCase();
  if (lower.includes("/")) {
    lower = lower.slice(lower.lastIndexOf("/") + 1);
  }
  for (let i = 0; i < REGION_PREFIXES.length; i += 1) {
    const prefix = REGION_PREFIXES[i];
    if (lower.startsWith(prefix)) {
      lower = lower.slice(prefix.length);
    }
  }
  for (let i = 0; i < VENDOR_PREFIXES.length; i += 1) {
    const prefix = VENDOR_PREFIXES[i];
    if (lower.startsWith(prefix)) {
      lower = lower.slice(prefix.length);
    }
  }
  return lower;
}

function isGpt5ChatBase(baseModel) {
  return baseModel === "gpt-5-chat" || baseModel.startsWith("gpt-5-chat-");
}

function isProSuffix(suffix) {
  return PRO_SUFFIX_RE.test(suffix || "");
}

function isNonReasoningQwen3(baseModel) {
  if (!baseModel.includes("qwen3")) return false;
  if (baseModel.includes("qwen3-coder")) return true;
  return baseModel.includes("-instruct") && !baseModel.includes("-thinking");
}

function isGroqQwen3Binary(rawLower, baseModel, providerLower) {
  if (providerLower !== "groq" && !rawLower.startsWith("groq/")) {
    return false;
  }
  if (!baseModel.includes("qwen3") || isNonReasoningQwen3(baseModel)) {
    return false;
  }
  return !(
    baseModel === "qwen3.8-27b" || baseModel.startsWith("qwen3.8-27b-")
  );
}

function claudeVersion(modelName) {
  const parts = String(modelName || "")
    .trim()
    .toLowerCase()
    .split(CLAUDE_SPLIT_RE)
    .filter(Boolean);
  for (let i = 0; i < parts.length; i += 1) {
    if (parts[i] !== "claude" || i + 1 === parts.length) continue;
    const family = parts[i + 1];
    let version = 0;
    if (
      i + 2 < parts.length &&
      parts[i + 2].length <= 2 &&
      /^\d+$/.test(parts[i + 2])
    ) {
      version = Number(parts[i + 2]) * 100;
      if (
        i + 3 < parts.length &&
        parts[i + 3].length <= 2 &&
        /^\d+$/.test(parts[i + 3])
      ) {
        version += Number(parts[i + 3]);
      }
    }
    return [family, version];
  }
  return ["", 0];
}

function claudeReasoningLevels(modelName) {
  const [family, version] = claudeVersion(modelName);
  let has = false;
  let highest = false;
  let xhigh = false;
  if (family === "opus") {
    has = version >= 405;
    highest = version >= 406;
    xhigh = version >= 407;
  } else if (family === "sonnet") {
    has = version >= 406;
    highest = version >= 406;
    xhigh = version >= 500;
  } else if (family === "haiku") {
    has = version >= 505;
    highest = version >= 505;
    xhigh = version >= 505;
  } else if (family === "fable" || family === "mythos") {
    has = true;
    highest = true;
    xhigh = version >= 500;
  }
  if (!has) return [];
  const levels = ["low", "medium", "high"];
  if (xhigh) levels.push("xhigh");
  if (highest) levels.push("max");
  return levels;
}

function geminiHasFamily(baseModel, family) {
  if (!baseModel.startsWith(family)) return false;
  const version = baseModel.slice(family.length);
  if (version === "") return true;
  if (
    version.startsWith("-preview") ||
    version.startsWith("-latest") ||
    version.startsWith("-cyber")
  ) {
    return true;
  }
  return version.length > 1 && version[0] === "-" && /\d/.test(version[1]);
}

function geminiReasoningLevels(baseModel) {
  if (!baseModel.startsWith("gemini")) return null;
  const normalized = baseModel.split("@")[0];
  for (let i = 0; i < GEMINI_THINKING_LEVELS.length; i += 1) {
    const [family, levels] = GEMINI_THINKING_LEVELS[i];
    if (geminiHasFamily(normalized, family)) {
      return [...levels];
    }
  }
  return [];
}

function openaiReasoningLevels(baseModel) {
  if (
    baseModel === "o1-preview" ||
    baseModel.startsWith("o1-preview-") ||
    baseModel === "o1-mini" ||
    baseModel.startsWith("o1-mini-")
  ) {
    return [];
  }
  if (OPENAI_O_SERIES_RE.test(baseModel)) {
    return ["low", "medium", "high"];
  }
  if (isGpt5ChatBase(baseModel)) {
    return [];
  }

  const m6 = OPENAI_GPT6_RE.exec(baseModel);
  if (m6) {
    const minorStr = m6[1];
    const suffix = m6[2] || "";
    const supportsNone =
      !isProSuffix(suffix) &&
      ((minorStr === undefined &&
        (suffix === "sol" ||
          suffix.startsWith("sol-") ||
          suffix === "luna" ||
          suffix.startsWith("luna-"))) ||
        (minorStr === "1" &&
          (suffix === "terra" || suffix.startsWith("terra-"))));
    return supportsNone
      ? ["none", "low", "medium", "high", "xhigh", "max"]
      : ["low", "medium", "high", "xhigh", "max"];
  }

  const m5 = OPENAI_GPT5_RE.exec(baseModel);
  if (m5) {
    const minorStr = m5[1];
    const suffix = m5[2] || "";
    const isPro = isProSuffix(suffix);
    if (minorStr === undefined) {
      if (isPro) return ["high"];
      return ["minimal", "low", "medium", "high"];
    }
    const minor = Number(minorStr);
    if (minor === 1) {
      if (isPro) return ["medium", "high"];
      if (suffix.includes("codex-max")) {
        return ["minimal", "low", "medium", "high", "xhigh"];
      }
      if (suffix.includes("codex") || suffix.includes("chat")) {
        return ["minimal", "low", "medium", "high"];
      }
      return ["none", "low", "medium", "high"];
    }
    if (minor >= 6) {
      if (isPro) return ["medium", "high", "xhigh", "max"];
      return ["none", "low", "medium", "high", "xhigh", "max"];
    }
    if (isPro) return ["medium", "high", "xhigh"];
    if (
      (minor === 2 || minor === 3) &&
      (suffix.includes("codex") || suffix.includes("chat"))
    ) {
      return ["none", "minimal", "low", "medium", "high", "xhigh"];
    }
    return ["none", "low", "medium", "high", "xhigh"];
  }

  if (
    baseModel.startsWith("gpt-4") ||
    baseModel.startsWith("gpt-3.5") ||
    baseModel.startsWith("gpt-3") ||
    baseModel.startsWith("chatgpt-")
  ) {
    return [];
  }
  return null;
}

function isExplicitlyNonReasoningModel(modelName, { provider, mode } = {}) {
  if (typeof modelName !== "string" || !modelName.trim()) return true;
  if (mode && NON_CHAT_MODES.has(String(mode).trim().toLowerCase())) {
    return true;
  }

  const raw = modelName.trim();
  const lower = raw.toLowerCase();
  const providerLower = String(provider || "").trim().toLowerCase();
  const base = stripModelPrefixes(raw);

  if (
    providerLower === "turing" ||
    providerLower === "protect" ||
    providerLower === "protect_flash" ||
    providerLower === "typesafe" ||
    lower.startsWith("turing_") ||
    lower.startsWith("protect") ||
    lower.startsWith("jev-") ||
    lower.startsWith("decision/") ||
    base.startsWith("turing_") ||
    base.startsWith("protect") ||
    base.startsWith("jev-")
  ) {
    return true;
  }

  if (NON_CHAT_MODALITY_RE.test(lower) || NON_CHAT_MODALITY_RE.test(base)) {
    return true;
  }

  if (
    base === "o1-preview" ||
    base.startsWith("o1-preview-") ||
    base === "o1-mini" ||
    base.startsWith("o1-mini-") ||
    isGpt5ChatBase(base) ||
    base.startsWith("gpt-4") ||
    base.startsWith("gpt-3.5") ||
    base.startsWith("gpt-3") ||
    base.startsWith("chatgpt-")
  ) {
    return true;
  }

  if (isNonReasoningQwen3(base)) return true;
  if (base.includes("grok") && base.includes("non-reasoning")) return true;
  if (MISTRAL_WITHOUT_REASONING_RE.test(base)) return true;

  return false;
}

function inferReasoningCapabilitiesFromName(modelName, { provider, mode } = {}) {
  if (
    typeof modelName !== "string" ||
    !modelName.trim() ||
    isExplicitlyNonReasoningModel(modelName, { provider, mode })
  ) {
    return { supportsReasoning: false, levels: [] };
  }

  const raw = modelName.trim();
  const lower = raw.toLowerCase();
  const providerLower = String(provider || "").trim().toLowerCase();
  const base = stripModelPrefixes(raw);

  // 1. Claude
  if (base.includes("claude")) {
    const levels = claudeReasoningLevels(raw);
    return { supportsReasoning: levels.length > 0, levels };
  }

  // 2. Gemini
  const geminiLevels = geminiReasoningLevels(base);
  if (geminiLevels !== null) {
    return { supportsReasoning: geminiLevels.length > 0, levels: geminiLevels };
  }

  // 3. OpenAI
  const openaiLevels = openaiReasoningLevels(base);
  if (openaiLevels !== null) {
    return { supportsReasoning: openaiLevels.length > 0, levels: openaiLevels };
  }

  // 4. DeepSeek-R1 & QwQ always reason (reasoning_effort stripped)
  if (base.includes("deepseek-r1") || base.startsWith("qwq")) {
    return { supportsReasoning: false, levels: [] };
  }

  // 5. Open-weight reasoning models on Groq / Fireworks / OpenRouter
  if (base.includes("gpt-oss")) {
    return { supportsReasoning: true, levels: ["low", "medium", "high"] };
  }
  if (base.includes("qwen3")) {
    if (isGroqQwen3Binary(lower, base, providerLower)) {
      return { supportsReasoning: true, levels: ["none", "medium"] };
    }
    return {
      supportsReasoning: true,
      levels: ["none", "low", "medium", "high"],
    };
  }

  // 6. Mistral / Magistral
  if (
    providerLower === "mistral" ||
    providerLower === "codestral" ||
    providerLower === "text-completion-codestral" ||
    MISTRAL_PREFIXES.some((prefix) => base.startsWith(prefix))
  ) {
    if (MISTRAL_WITH_REASONING_RE.test(base)) {
      return {
        supportsReasoning: true,
        levels: ["none", "low", "medium", "high"],
      };
    }
    return { supportsReasoning: false, levels: [] };
  }

  // 7. xAI Grok
  if (providerLower === "xai" || base.startsWith("grok")) {
    if (base.startsWith("grok-3-mini")) {
      return { supportsReasoning: true, levels: ["low", "high"] };
    }
    if (GROK_4_XHIGH_RE.test(base)) {
      return {
        supportsReasoning: true,
        levels: ["low", "medium", "high", "xhigh"],
      };
    }
    if (GROK_4_STD_RE.test(base)) {
      return { supportsReasoning: true, levels: ["low", "medium", "high"] };
    }
    return { supportsReasoning: false, levels: [] };
  }

  return null;
}

/**
 * Resolve `{ supportsReasoning: boolean, levels: string[] }` for any model
 * object or model identifier string.
 */
export function resolveModelReasoningCapabilities(
  modelOrName,
  { explicitLevels, supportedParameters, provider, mode } = {},
) {
  const isObj =
    modelOrName &&
    typeof modelOrName === "object" &&
    !Array.isArray(modelOrName);
  const name = isObj
    ? modelOrName.model_name ||
      modelOrName.modelName ||
      modelOrName.id ||
      modelOrName.value ||
      ""
    : String(modelOrName || "");
  const resolvedProvider =
    provider ||
    (isObj
      ? modelOrName.providers || modelOrName.provider || modelOrName.vendor
      : "");
  const resolvedMode = mode || (isObj ? modelOrName.mode || modelOrName.type : "");

  // 1. Explicit override passed by caller
  if (Array.isArray(explicitLevels) && explicitLevels.length > 0) {
    const normalized = normalizeReasoningLevels(explicitLevels);
    return {
      supportsReasoning: normalized.length > 0,
      levels: normalized,
    };
  }

  // 2. Backend #18566 contract fields (`supports_reasoning` / `reasoning_levels`)
  if (isObj && typeof modelOrName.supports_reasoning === "boolean") {
    if (!modelOrName.supports_reasoning) {
      return { supportsReasoning: false, levels: [] };
    }
    const apiLevels = normalizeReasoningLevels(modelOrName.reasoning_levels);
    if (apiLevels.length > 0) {
      return { supportsReasoning: true, levels: apiLevels };
    }
    const inferred = inferReasoningCapabilitiesFromName(name, {
      provider: resolvedProvider,
      mode: resolvedMode,
    });
    return {
      supportsReasoning: true,
      levels:
        inferred?.levels?.length > 0
          ? inferred.levels
          : ["low", "medium", "high"],
    };
  }

  if (isObj && Array.isArray(modelOrName.reasoning_levels)) {
    const apiLevels = normalizeReasoningLevels(modelOrName.reasoning_levels);
    if (apiLevels.length > 0) {
      return { supportsReasoning: true, levels: apiLevels };
    }
  }

  // 3. Exact #18566 table inference (returns null ONLY for uncatalogued families)
  const inferred = inferReasoningCapabilitiesFromName(name, {
    provider: resolvedProvider,
    mode: resolvedMode,
  });
  if (inferred !== null) {
    return inferred;
  }

  // 4. Gateway catalog `supported_parameters` fallback (for uncatalogued/new models)
  const params = Array.isArray(supportedParameters)
    ? supportedParameters
    : isObj && Array.isArray(modelOrName.supported_parameters)
      ? modelOrName.supported_parameters
      : null;

  if (
    params &&
    (params.includes("reasoning_effort") || params.includes("reasoning")) &&
    !isExplicitlyNonReasoningModel(name, {
      provider: resolvedProvider,
      mode: resolvedMode,
    })
  ) {
    return {
      supportsReasoning: true,
      levels: ["low", "medium", "high"],
    };
  }

  return { supportsReasoning: false, levels: [] };
}
