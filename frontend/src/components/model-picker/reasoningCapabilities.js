// Canonical reasoning_effort metadata and per-model capability resolution.
// Aligned with backend #18566 (`futureagi/agentic_eval/core/utils/reasoning_capabilities.py`)
// and `agentcc-gateway` provider translation tables.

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
    value: null,
    label: "Auto",
    menuLabel: "Auto (Default)",
    hint: "Model\u2019s default reasoning",
  },
  none: {
    value: "none",
    label: "Off",
    menuLabel: "Off",
    hint: "Disable extended thinking",
  },
  minimal: {
    value: "minimal",
    label: "Minimal",
    menuLabel: "Minimal",
    hint: "Fastest, lightest thinking",
  },
  low: {
    value: "low",
    label: "Low",
    menuLabel: "Low",
    hint: "Quick reasoning steps",
  },
  medium: {
    value: "medium",
    label: "Medium",
    menuLabel: "Medium",
    hint: "Balanced depth and speed",
  },
  high: {
    value: "high",
    label: "High",
    menuLabel: "High",
    hint: "Deep multi-step reasoning",
  },
  xhigh: {
    value: "xhigh",
    label: "Extra high",
    menuLabel: "Extra high",
    hint: "Maximum depth on complex tasks",
  },
  max: {
    value: "max",
    label: "Max",
    menuLabel: "Max",
    hint: "Unconstrained thinking budget",
  },
});

// Ordered port of backend `_GEMINI_THINKING_LEVELS` (specific prefixes first).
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

const NON_CHAT_MODALITY_RE =
  /(^|\/|-)(whisper|tts|transcribe|embed|embedding|rerank|dall-e|imagen|imagegeneration|moderation|guard|scribe|aura|voxtral|pixtral)(-|$|\/|\d)|(-image|-tts|-audio|-realtime|nano-banana|search-api)(-[0-9]+|$)/i;

const MISTRAL_WITHOUT_REASONING_RE =
  /(codestral|devstral|ministral|pixtral|voxtral)|^open-|^mistral-(tiny|nemo|saba|embed|7b)|^mixtral|^mistral-(small|medium|large)-(2[0-5]\d\d|3-[0-2](-2[0-5]\d\d)?)$|^mistral-large-3$/i;

const MISTRAL_WITH_REASONING_RE =
  /^(magistral|mistral-small-(4|2[6-9]\d\d)|mistral-medium-(3[.-]5|[4-9])|mistral-large-([4-9]|2[6-9]\d\d)|mistral-[5-9])/i;

const OPENAI_O_SERIES_RE = /^(o1|o3|o4)(-(mini|pro))?(-\d{4}-\d{2}-\d{2})?$/i;
const OPENAI_GPT5_RE = /^gpt-5(?:\.(\d+))?(?:-(.+))?$/i;
const OPENAI_GPT6_RE = /^gpt-6(?:\.(\d+))?(?:-(.+))?$/i;
const PRO_SUFFIX_RE = /(?:^|-)pro(?:-|$)/i;
const GROK_4_STD_RE = /^grok-4\.[3-6](?:[-.]|$)/i;
const GROK_4_XHIGH_RE = /^grok-4\.[7-9](?:[-.]|$)/i;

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
  "image",
]);

function normalizeModelTail(modelName) {
  if (typeof modelName !== "string") return "";
  let s = modelName.trim().toLowerCase();
  if (!s) return "";
  if (s.includes("/")) {
    s = s.split("/").pop() || s;
  }
  if (s.includes(":")) {
    s = s.split(":")[0] || s;
  }
  // Normalize Bedrock / provider prefixes like "us.anthropic.claude-..."
  const dotParts = s.split(".");
  if (
    dotParts.length >= 3 &&
    (dotParts[0] === "us" || dotParts[0] === "eu" || dotParts[0] === "ap" || dotParts[0] === "anthropic")
  ) {
    const claudeIdx = dotParts.findIndex((p) => p.startsWith("claude"));
    if (claudeIdx >= 0) s = dotParts.slice(claudeIdx).join(".");
  }
  return s;
}

export function normalizeReasoningLevels(levels) {
  if (!Array.isArray(levels)) return [];
  const seen = new Set();
  const ordered = [];
  const rawSet = new Set(
    levels
      .map((l) => (typeof l === "string" ? l.trim().toLowerCase() : ""))
      .filter((l) => REASONING_EFFORT_SET.has(l)),
  );
  for (const level of REASONING_EFFORT_LEVELS) {
    if (rawSet.has(level) && !seen.has(level)) {
      seen.add(level);
      ordered.push(level);
    }
  }
  return ordered;
}

export function parseReasoningEffort(value) {
  if (value == null) return null;
  if (typeof value !== "string") return null;
  const trimmed = value.trim().toLowerCase();
  if (!trimmed || trimmed === "auto" || trimmed === "default") return null;
  return REASONING_EFFORT_SET.has(trimmed) ? trimmed : null;
}

export function sanitizeReasoningEffort(value, allowedLevels) {
  const parsed = parseReasoningEffort(value);
  if (!parsed) return null;
  if (Array.isArray(allowedLevels) && allowedLevels.length > 0) {
    return allowedLevels.includes(parsed) ? parsed : null;
  }
  return parsed;
}

function claudeLevels(tail) {
  if (!tail.includes("claude")) return null;
  // Parse family + major.minor (e.g. claude-opus-4-6, claude-4.6-sonnet, claude-sonnet-4.5)
  const familyMatch = tail.match(/\b(opus|sonnet|haiku)\b/);
  const family = familyMatch ? familyMatch[1] : null;
  // Match version digits like 4-7, 4.6, 3-7, 5-0, 5.5
  const verMatch =
    tail.match(/(?:opus|sonnet|haiku)[-_.](\d+)(?:[-_.](\d+))?/) ||
    tail.match(/claude[-_.](\d+)(?:[-_.](\d+))?/);
  if (!verMatch) return null;
  const major = Number(verMatch[1]);
  const minor = verMatch[2] != null && verMatch[2].length <= 2 ? Number(verMatch[2]) : 0;

  if (major < 3 || (major === 3 && minor < 7)) return [];
  if (major === 3 && minor >= 7) return ["low", "medium", "high"];
  if (major >= 5) {
    if (family === "haiku" && major === 5 && minor < 5) {
      return ["low", "medium", "high", "max"];
    }
    return ["low", "medium", "high", "xhigh", "max"];
  }
  if (major === 4) {
    if (family === "opus") {
      if (minor >= 7) return ["low", "medium", "high", "xhigh", "max"];
      if (minor === 6) return ["low", "medium", "high", "max"];
      return ["low", "medium", "high"];
    }
    if (family === "sonnet") {
      if (minor >= 6) return ["low", "medium", "high", "max"];
      return ["low", "medium", "high"];
    }
    if (family === "haiku") {
      if (minor >= 5) return ["low", "medium", "high"];
      return [];
    }
    return ["low", "medium", "high"];
  }
  return [];
}

function inferReasoningLevels(modelName, { provider, mode, supportedParameters } = {}) {
  if (!modelName || typeof modelName !== "string") return [];
  const raw = modelName.trim().toLowerCase();
  const prov = String(provider || "").trim().toLowerCase();
  const modeLower = String(mode || "").trim().toLowerCase();

  if (modeLower && NON_CHAT_MODES.has(modeLower)) return [];
  if (NON_CHAT_MODALITY_RE.test(raw)) return [];

  // Built-in Turing and Jev / Decision judges do not take reasoning_effort
  if (
    prov === "turing" ||
    prov === "typesafe" ||
    raw.startsWith("turing_") ||
    raw.startsWith("jev-") ||
    raw.startsWith("jev_") ||
    raw.startsWith("decision/")
  ) {
    return [];
  }

  const tail = normalizeModelTail(raw);

  // Explicit always-on / non-configurable reasoning models
  if (tail.startsWith("deepseek-r1") || tail.startsWith("qwq")) {
    return [];
  }

  // Claude
  if (tail.includes("claude")) {
    return claudeLevels(tail) || [];
  }

  // Gemini
  if (tail.startsWith("gemini-")) {
    for (const [prefix, levels] of GEMINI_THINKING_LEVELS) {
      if (tail.startsWith(prefix)) return [...levels];
    }
    return [];
  }

  // OpenAI o-series
  if (OPENAI_O_SERIES_RE.test(tail)) {
    return ["low", "medium", "high"];
  }

  // OpenAI GPT-5 / GPT-6
  const gpt5 = tail.match(OPENAI_GPT5_RE);
  if (gpt5) {
    const minor = gpt5[1] ? Number(gpt5[1]) : 0;
    const suffix = gpt5[2] || "";
    if (suffix.includes("chat")) return [];
    if (PRO_SUFFIX_RE.test(suffix)) {
      return minor >= 2 ? ["medium", "high", "xhigh"] : ["high"];
    }
    if (minor >= 2) {
      return ["none", "minimal", "low", "medium", "high", "xhigh"];
    }
    if (minor === 1) {
      return ["none", "low", "medium", "high"];
    }
    return ["minimal", "low", "medium", "high"];
  }

  const gpt6 = tail.match(OPENAI_GPT6_RE);
  if (gpt6) {
    const suffix = gpt6[2] || "";
    if (PRO_SUFFIX_RE.test(suffix)) return ["medium", "high", "xhigh"];
    return ["none", "minimal", "low", "medium", "high", "xhigh"];
  }

  // GPT-OSS
  if (tail.startsWith("gpt-oss")) {
    return ["low", "medium", "high"];
  }

  // Grok
  if (GROK_4_XHIGH_RE.test(tail)) {
    return ["low", "medium", "high", "xhigh"];
  }
  if (GROK_4_STD_RE.test(tail) || tail.startsWith("grok-3-mini")) {
    return ["low", "medium", "high"];
  }

  // Mistral
  if (tail.includes("mistral") || tail.startsWith("magistral") || tail.includes("stral")) {
    if (MISTRAL_WITHOUT_REASONING_RE.test(tail)) return [];
    if (MISTRAL_WITH_REASONING_RE.test(tail)) {
      return ["none", "low", "medium", "high"];
    }
    return [];
  }

  // Fallback to gateway catalog `supported_parameters` when present
  if (Array.isArray(supportedParameters) && supportedParameters.length > 0) {
    const hasReasoningParam =
      supportedParameters.includes("reasoning_effort") ||
      supportedParameters.includes("reasoning") ||
      supportedParameters.includes("include_reasoning");
    if (hasReasoningParam) {
      return ["low", "medium", "high"];
    }
  }

  return [];
}

/**
 * Resolve reasoning capability & valid levels for a model.
 *
 * Priority:
 *  1. Explicit `explicitLevels` (e.g., from `GET /model-hub/develops/model_parameters`)
 *  2. Server #18566 fields on model object (`supports_reasoning` + `reasoning_levels`)
 *  3. Client mirror of #18566 `reasoning_capabilities.py` + gateway `supported_parameters`
 */
export function resolveModelReasoningCapabilities(
  modelOrItem,
  { supportedParameters, explicitLevels, supportsReasoning: explicitSupports } = {},
) {
  if (explicitSupports === false) {
    return { supportsReasoning: false, levels: [] };
  }

  const normalizedExplicit = normalizeReasoningLevels(explicitLevels);
  if (normalizedExplicit.length > 0) {
    return { supportsReasoning: true, levels: normalizedExplicit };
  }

  if (modelOrItem && typeof modelOrItem === "object") {
    const serverSupports =
      modelOrItem.supports_reasoning ?? modelOrItem.supportsReasoning;
    const serverLevels = normalizeReasoningLevels(
      modelOrItem.reasoning_levels ?? modelOrItem.reasoningLevels,
    );
    if (serverSupports === false) {
      return { supportsReasoning: false, levels: [] };
    }
    if (serverSupports === true && serverLevels.length > 0) {
      return { supportsReasoning: true, levels: serverLevels };
    }
    const name =
      modelOrItem.model_name ??
      modelOrItem.modelName ??
      modelOrItem.id ??
      modelOrItem.name ??
      "";
    const provider =
      modelOrItem.providers ?? modelOrItem.provider ?? modelOrItem.vendor ?? "";
    const mode = modelOrItem.type ?? modelOrItem.mode ?? "";
    const params =
      supportedParameters ??
      modelOrItem.supported_parameters ??
      modelOrItem.model?.supported_parameters;
    const inferred = inferReasoningLevels(name, {
      provider,
      mode,
      supportedParameters: params,
    });
    return {
      supportsReasoning: inferred.length > 0,
      levels: inferred,
    };
  }

  if (typeof modelOrItem === "string" && modelOrItem.trim()) {
    const inferred = inferReasoningLevels(modelOrItem, { supportedParameters });
    return {
      supportsReasoning: inferred.length > 0,
      levels: inferred,
    };
  }

  return { supportsReasoning: false, levels: [] };
}

export function reasoningLevelLabel(level, { compact = false } = {}) {
  const parsed = parseReasoningEffort(level);
  if (!parsed) {
    return compact ? REASONING_LEVEL_META.auto.label : "Thinking: Auto";
  }
  const meta = REASONING_LEVEL_META[parsed];
  return compact ? meta.label : `Thinking: ${meta.label}`;
}
