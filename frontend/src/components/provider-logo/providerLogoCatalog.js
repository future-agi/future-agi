// Consolidated provider/vendor artwork registry for Future AGI.
// Only bundled local assets under /assets/ or /icons/ or /favicon/ are ever
// returned — remote API logo URLs are never trusted or rendered.
//
// Upstream managed routing labels (including legacy vendor aliases) map to
// Future AGI ("future_agi") so white-labeling stays consistent across the app.

export const GENERIC_PROVIDER_LOGO = "/assets/icons/settings/AIProviders.svg";
export const FUTURE_AGI_LOGO_SVG = "/favicon/logo.svg";

// Providers whose raster/monochrome mark is dark on transparent and needs
// inversion in dark mode when no dedicated dark SVG exists.
const DARK_MODE_INVERT_PATHS = new Set([
  "/icons/settings/openai.png",
  "/assets/icons/apps/ollama-mcp.svg",
  "/assets/provider-logos/ollama.png",
]);

/**
 * Canonical logo descriptors keyed by normalized provider/vendor slug.
 * `kind: "fagi"` renders the theme-colored Future AGI SVG mask (crisp in light & dark).
 * `src` / `darkSrc` point exclusively to verified local files under frontend/public/.
 */
export const PROVIDER_LOGO_REGISTRY = Object.freeze({
  // Future AGI / Turing / Managed credits / white-labeled decision routing
  future_agi: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  futureagi: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  fagi: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  turing: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  decision_model: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  // White-label any managed vendor alias to Future AGI
  vercel: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  vercel_managed: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },
  vercel_ai_gateway: {
    id: "future_agi",
    label: "Future AGI",
    kind: "fagi",
    initials: "FA",
  },

  // Major LLM & cloud providers (crisp SVGs with light/dark variants)
  openai: {
    id: "openai",
    label: "OpenAI",
    src: "/assets/icons/apps/openai.svg",
    darkSrc: "/assets/icons/apps/openai-dark.svg",
    initials: "OA",
  },
  text_completion_openai: {
    id: "openai",
    label: "OpenAI",
    src: "/assets/icons/apps/openai.svg",
    darkSrc: "/assets/icons/apps/openai-dark.svg",
    initials: "OA",
  },
  anthropic: {
    id: "anthropic",
    label: "Anthropic",
    src: "/assets/icons/apps/anthropic.svg",
    darkSrc: "/assets/icons/apps/anthropic-dark.svg",
    initials: "AN",
  },
  claude: {
    id: "anthropic",
    label: "Anthropic",
    src: "/assets/icons/apps/anthropic.svg",
    darkSrc: "/assets/icons/apps/anthropic-dark.svg",
    initials: "AN",
  },
  google: {
    id: "google",
    label: "Google Gemini",
    src: "/assets/icons/apps/google-gemini.svg",
    initials: "GG",
  },
  gemini: {
    id: "google",
    label: "Google Gemini",
    src: "/assets/icons/apps/google-gemini.svg",
    initials: "GG",
  },
  vertex: {
    id: "vertex_ai",
    label: "Google Vertex AI",
    src: "/assets/provider-logos/vertex-ai.png",
    initials: "VX",
  },
  vertex_ai: {
    id: "vertex_ai",
    label: "Google Vertex AI",
    src: "/assets/provider-logos/vertex-ai.png",
    initials: "VX",
  },
  bedrock: {
    id: "bedrock",
    label: "AWS Bedrock",
    src: "/assets/icons/apps/aws.svg",
    initials: "AW",
  },
  aws: {
    id: "bedrock",
    label: "AWS Bedrock",
    src: "/assets/icons/apps/aws.svg",
    initials: "AW",
  },
  amazon: {
    id: "bedrock",
    label: "AWS Bedrock",
    src: "/assets/icons/apps/aws.svg",
    initials: "AW",
  },
  azure: {
    id: "azure",
    label: "Azure OpenAI",
    src: "/assets/icons/apps/microsoft-azure.svg",
    initials: "AZ",
  },
  azure_ai: {
    id: "azure",
    label: "Azure OpenAI",
    src: "/assets/icons/apps/microsoft-azure.svg",
    initials: "AZ",
  },
  microsoft: {
    id: "azure",
    label: "Azure OpenAI",
    src: "/assets/icons/apps/microsoft-azure.svg",
    initials: "AZ",
  },
  xai: {
    id: "xai",
    label: "xAI",
    src: "/assets/icons/apps/vendor-xai.svg",
    darkSrc: "/assets/icons/apps/vendor-xai-dark.svg",
    initials: "XA",
  },
  x_ai: {
    id: "xai",
    label: "xAI",
    src: "/assets/icons/apps/vendor-xai.svg",
    darkSrc: "/assets/icons/apps/vendor-xai-dark.svg",
    initials: "XA",
  },
  grok: {
    id: "xai",
    label: "xAI",
    src: "/assets/icons/apps/vendor-xai.svg",
    darkSrc: "/assets/icons/apps/vendor-xai-dark.svg",
    initials: "XA",
  },
  deepseek: {
    id: "deepseek",
    label: "DeepSeek",
    src: "/assets/icons/apps/deepseek.svg",
    initials: "DS",
  },
  mistral: {
    id: "mistral",
    label: "Mistral",
    src: "/assets/icons/apps/mistral-ai.svg",
    darkSrc: "/assets/icons/apps/mistral-ai-dark.svg",
    initials: "MI",
  },
  mistralai: {
    id: "mistral",
    label: "Mistral",
    src: "/assets/icons/apps/mistral-ai.svg",
    darkSrc: "/assets/icons/apps/mistral-ai-dark.svg",
    initials: "MI",
  },
  mistral_ai: {
    id: "mistral",
    label: "Mistral",
    src: "/assets/icons/apps/mistral-ai.svg",
    darkSrc: "/assets/icons/apps/mistral-ai-dark.svg",
    initials: "MI",
  },
  codestral: {
    id: "mistral",
    label: "Mistral",
    src: "/assets/icons/apps/mistral-ai.svg",
    darkSrc: "/assets/icons/apps/mistral-ai-dark.svg",
    initials: "MI",
  },
  text_completion_codestral: {
    id: "mistral",
    label: "Mistral",
    src: "/assets/icons/apps/mistral-ai.svg",
    darkSrc: "/assets/icons/apps/mistral-ai-dark.svg",
    initials: "MI",
  },
  groq: {
    id: "groq",
    label: "Groq",
    src: "/assets/icons/apps/groq.svg",
    initials: "GQ",
  },
  openrouter: {
    id: "openrouter",
    label: "OpenRouter",
    src: "/assets/icons/apps/openrouter.svg",
    initials: "OR",
  },
  meta: {
    id: "meta",
    label: "Meta",
    src: "/assets/icons/apps/vendor-meta.svg",
    initials: "ML",
  },
  meta_llama: {
    id: "meta",
    label: "Meta",
    src: "/assets/icons/apps/vendor-meta.svg",
    initials: "ML",
  },
  llama: {
    id: "meta",
    label: "Meta",
    src: "/assets/icons/apps/vendor-meta.svg",
    initials: "ML",
  },
  qwen: {
    id: "qwen",
    label: "Qwen",
    src: "/assets/icons/apps/vendor-qwen.svg",
    initials: "QW",
  },
  dashscope: {
    id: "qwen",
    label: "Qwen",
    src: "/assets/icons/apps/vendor-qwen.svg",
    initials: "QW",
  },
  alibaba: {
    id: "qwen",
    label: "Qwen",
    src: "/assets/icons/apps/vendor-qwen.svg",
    initials: "QW",
  },
  perplexity: {
    id: "perplexity",
    label: "Perplexity",
    src: "/assets/icons/apps/perplexity.svg",
    initials: "PX",
  },
  together: {
    id: "together_ai",
    label: "Together AI",
    src: "/assets/icons/apps/together-ai.svg",
    initials: "TG",
  },
  together_ai: {
    id: "together_ai",
    label: "Together AI",
    src: "/assets/icons/apps/together-ai.svg",
    initials: "TG",
  },
  fireworks: {
    id: "fireworks_ai",
    label: "Fireworks AI",
    src: "/assets/icons/apps/fireworks-ai.svg",
    initials: "FW",
  },
  fireworks_ai: {
    id: "fireworks_ai",
    label: "Fireworks AI",
    src: "/assets/icons/apps/fireworks-ai.svg",
    initials: "FW",
  },
  cohere: {
    id: "cohere",
    label: "Cohere",
    src: "/icons/settings/cohere.png",
    initials: "CO",
  },
  cohere_chat: {
    id: "cohere",
    label: "Cohere",
    src: "/icons/settings/cohere.png",
    initials: "CO",
  },
  huggingface: {
    id: "huggingface",
    label: "Hugging Face",
    src: "/icons/settings/huggingface.png",
    initials: "HF",
  },
  hugging_face: {
    id: "huggingface",
    label: "Hugging Face",
    src: "/icons/settings/huggingface.png",
    initials: "HF",
  },
  cerebras: {
    id: "cerebras",
    label: "Cerebras",
    src: "/assets/icons/apps/cerebras-ai.svg",
    initials: "CB",
  },
  cloudflare: {
    id: "cloudflare",
    label: "Cloudflare",
    src: "/assets/icons/apps/cloudflare.svg",
    initials: "CF",
  },
  replicate: {
    id: "replicate",
    label: "Replicate",
    src: "/assets/icons/apps/replicate.svg",
    initials: "RP",
  },
  ollama: {
    id: "ollama",
    label: "Ollama",
    src: "/assets/icons/apps/ollama-mcp.svg",
    initials: "OL",
  },
  deepgram: {
    id: "deepgram",
    label: "Deepgram",
    src: "/assets/provider-logos/deepgram-2026.svg",
    initials: "DG",
  },
  elevenlabs: {
    id: "elevenlabs",
    label: "ElevenLabs",
    src: "/assets/provider-logos/elevenlabs.svg",
    initials: "EL",
  },
  cartesia: {
    id: "cartesia",
    label: "Cartesia",
    src: "/assets/icons/apps/cartesia.svg",
    initials: "CT",
  },
  databricks: {
    id: "databricks",
    label: "Databricks",
    src: "/assets/provider-logos/databricks-small.png",
    initials: "DB",
  },
  voyage: {
    id: "voyage",
    label: "Voyage AI",
    src: "/assets/provider-logos/voyage-ai.png",
    initials: "VY",
  },
  ai21: {
    id: "ai21",
    label: "AI21",
    src: "/assets/provider-logos/ai21-small.png",
    initials: "A2",
  },
  sagemaker: {
    id: "sagemaker",
    label: "SageMaker",
    src: "/assets/provider-logos/Sagemaker.png",
    initials: "SM",
  },
  deepinfra: {
    id: "deepinfra",
    label: "DeepInfra",
    src: "/assets/provider-logos/deepinfram-small.jpeg",
    initials: "DI",
  },
  friendliai: {
    id: "friendliai",
    label: "FriendliAI",
    src: "/assets/provider-logos/friendliai-small.jpeg",
    initials: "FR",
  },
  anyscale: {
    id: "anyscale",
    label: "Anyscale",
    src: "/assets/provider-logos/anyscale-small.png",
    initials: "AS",
  },
  nlp_cloud: {
    id: "nlp_cloud",
    label: "NLP Cloud",
    src: "/assets/provider-logos/nlp-cloud.png",
    initials: "NC",
  },
  aleph_alpha: {
    id: "aleph_alpha",
    label: "Aleph Alpha",
    src: "/assets/provider-logos/aleph-alpha-small.jpeg",
    initials: "AA",
  },
  palm: {
    id: "palm",
    label: "PaLM",
    src: "/assets/provider-logos/palm.png",
    initials: "PL",
  },
  inworld: {
    id: "inworld",
    label: "Inworld",
    src: "/assets/provider-logos/inworld-small.png",
    initials: "IW",
  },
  rime: {
    id: "rime",
    label: "Rime",
    src: "/assets/provider-logos/rime-small.png",
    initials: "RM",
  },
  neuphonic: {
    id: "neuphonic",
    label: "Neuphonic",
    src: "/assets/provider-logos/neuphonic-small.png",
    initials: "NP",
  },
  hume: {
    id: "hume",
    label: "Hume",
    src: "/assets/provider-logos/hume-small.png",
    initials: "HM",
  },
  lmnt: {
    id: "lmnt",
    label: "LMNT",
    src: "/assets/provider-logos/lmnt-small.png",
    initials: "LM",
  },
  typesafe: {
    id: "typesafe",
    label: "TypeSafe",
    initials: "TS",
  },
  kimi: {
    id: "kimi",
    label: "Moonshot AI",
    initials: "KM",
  },
  moonshot: {
    id: "kimi",
    label: "Moonshot AI",
    initials: "KM",
  },
  moonshotai: {
    id: "kimi",
    label: "Moonshot AI",
    initials: "KM",
  },
});

const MODEL_PREFIX_PROVIDERS = [
  [/^turing_/i, "future_agi"],
  [/^jev[-_]/i, "typesafe"],
  [/^(gpt-|o1($|-)|o3($|-)|o4($|-)|chatgpt|dall-e|whisper|tts-|text-embedding)/i, "openai"],
  [/^claude/i, "anthropic"],
  [/^(gemini|gemma|imagen)/i, "google"],
  [/^grok/i, "xai"],
  [/^deepseek/i, "deepseek"],
  [/^(mistral|mixtral|codestral|devstral|magistral|pixtral|ministral|voxtral)/i, "mistral"],
  [/^(llama|meta-llama)/i, "meta"],
  [/^qwen/i, "qwen"],
  [/^(command-|embed-english|embed-multilingual|rerank-)/i, "cohere"],
  [/^(sonar|pplx-)/i, "perplexity"],
];

function extractRawIdentity(input) {
  if (input == null) return { provider: "", modelName: "" };
  if (typeof input === "string") {
    return { provider: input, modelName: input };
  }
  if (typeof input === "object") {
    const rawProvider =
      input.providers ??
      input.provider ??
      input.provider_id ??
      input.vendor ??
      input.vendorSlug ??
      input.id ??
      "";
    const provider = Array.isArray(rawProvider)
      ? rawProvider[0] ?? ""
      : rawProvider;
    const modelName =
      input.model_name ?? input.modelName ?? input.name ?? input.value ?? "";
    return {
      provider: typeof provider === "string" ? provider : "",
      modelName: typeof modelName === "string" ? modelName : "",
    };
  }
  return { provider: "", modelName: "" };
}

export function normalizeProviderKey(raw) {
  if (typeof raw !== "string") return "";
  const trimmed = raw.trim().toLowerCase();
  if (!trimmed || /^https?:\/\//.test(trimmed)) return "";
  // Extract first segment when given a slash-delimited model id like "anthropic/claude-opus-4.6"
  // or routed gateway id like "openrouter/anthropic/claude-opus-4.6".
  const parts = trimmed.split("/").filter(Boolean);
  let candidate = parts[0] || trimmed;
  if (
    (candidate === "openrouter" ||
      candidate === "decision" ||
      candidate === "future_agi" ||
      candidate === "vercel") &&
    parts.length > 2
  ) {
    candidate = parts[1];
  }
  return candidate.replace(/[\s-]+/g, "_");
}

function lookupEntry(key) {
  if (!key) return null;
  if (Object.hasOwn(PROVIDER_LOGO_REGISTRY, key)) {
    return PROVIDER_LOGO_REGISTRY[key];
  }
  if (key.startsWith("vertex_ai")) {
    return PROVIDER_LOGO_REGISTRY.vertex_ai;
  }
  if (key.startsWith("fireworks_ai")) {
    return PROVIDER_LOGO_REGISTRY.fireworks_ai;
  }
  if (key.startsWith("bedrock") || key.startsWith("amazon")) {
    return PROVIDER_LOGO_REGISTRY.bedrock;
  }
  if (key.startsWith("azure")) {
    return PROVIDER_LOGO_REGISTRY.azure;
  }
  return null;
}

function inferProviderFromModelName(modelName) {
  if (typeof modelName !== "string" || !modelName.trim()) return null;
  const trimmed = modelName.trim();
  const tail = trimmed.includes("/") ? trimmed.split("/").pop() : trimmed;
  for (const [pattern, slug] of MODEL_PREFIX_PROVIDERS) {
    if (pattern.test(tail)) return slug;
  }
  return null;
}

export function computeProviderInitials(name) {
  const words = String(name || "AI")
    .replace(/[_-]+/g, " ")
    .split(/[^a-zA-Z0-9]+/)
    .filter(Boolean);
  if (!words.length) return "AI";
  const letters =
    words.length > 1 ? words[0][0] + words[1][0] : words[0].slice(0, 2);
  return letters.toUpperCase();
}

/**
 * Resolves a provider/model descriptor to a safe, bundled local logo spec.
 * Never returns external URLs.
 */
export function resolveProviderLogo(providerOrModel, mode = "light") {
  const { provider, modelName } = extractRawIdentity(providerOrModel);
  const directKey = normalizeProviderKey(provider);
  let entry = lookupEntry(directKey);

  // If provider is generic/empty/custom or unrecognized, check modelName prefix/slug.
  if (!entry && modelName) {
    const slashKey = modelName.includes("/")
      ? normalizeProviderKey(modelName)
      : "";
    entry = lookupEntry(slashKey);
    if (!entry) {
      const inferred = inferProviderFromModelName(modelName);
      if (inferred) entry = lookupEntry(inferred);
    }
  }

  if (entry) {
    if (entry.kind === "fagi") {
      return {
        id: entry.id,
        label: entry.label,
        kind: "fagi",
        src: FUTURE_AGI_LOGO_SVG,
        invertInDark: false,
        initials: entry.initials,
      };
    }
    const src = mode === "dark" && entry.darkSrc ? entry.darkSrc : entry.src || null;
    const invertInDark =
      mode === "dark" &&
      !entry.darkSrc &&
      Boolean(src) &&
      DARK_MODE_INVERT_PATHS.has(src);
    return {
      id: entry.id,
      label: entry.label,
      kind: src ? "image" : "monogram",
      src,
      invertInDark,
      initials: entry.initials || computeProviderInitials(entry.label),
    };
  }

  const label = provider || modelName || "Provider";
  return {
    id: directKey || "custom",
    label,
    kind: "fallback",
    src: GENERIC_PROVIDER_LOGO,
    invertInDark: false,
    initials: computeProviderInitials(label),
  };
}
