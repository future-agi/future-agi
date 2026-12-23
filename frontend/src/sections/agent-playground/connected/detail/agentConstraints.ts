import { sourceLabel } from "src/sections/common/agents/connectedAgentLabels";

export type EpochSurfaceId = "prompt" | "tools" | "settings" | "code";
export type EpochModelMode = "locked" | "approved";

export interface AgentEpochModelConstraint {
  mode: EpochModelMode;
  approved: string[];
}

export interface AgentEpochConstraints {
  surfaces: EpochSurfaceId[];
  locked_paths: string[];
  model: AgentEpochModelConstraint;
  budget_credits: number;
  max_minutes: number | null;
  cost_margin_pct: number;
  reply_latency_margin_pct: number;
}

export interface AgentEpochConstraintsPatch {
  surfaces?: EpochSurfaceId[];
  locked_paths?: string[];
  model?: Partial<AgentEpochModelConstraint>;
  budget_credits?: number;
  max_minutes?: number | null;
  cost_margin_pct?: number;
  reply_latency_margin_pct?: number;
}

export interface AgentMustPassEnvironment {
  id: string;
  name: string;
  count: number;
}

export interface AgentMustPassSummary {
  total: number;
  environments: AgentMustPassEnvironment[];
}

export interface SurfaceDefinition {
  id: EpochSurfaceId;
  label: string;
  covers: string;
  hint: string;
}

export const SURFACE_ORDER: readonly EpochSurfaceId[] = [
  "prompt",
  "tools",
  "settings",
  "code",
];

// Safe defaults when an agent has no saved rules: missing never means everything.
export const DEFAULT_EPOCH_CONSTRAINTS: AgentEpochConstraints = {
  surfaces: ["prompt", "tools"],
  locked_paths: [],
  model: { mode: "locked", approved: [] },
  budget_credits: 15,
  max_minutes: null,
  cost_margin_pct: 25,
  reply_latency_margin_pct: 25,
};

export const COMMON_APPROVED_MODELS: readonly string[] = [
  "gpt-5",
  "gpt-4.1",
  "gpt-4o",
  "claude-sonnet-4-6",
  "gemini-2.5-pro",
];

/** Canonical model key matching backend agent_fix.model_key (lowercase, provider-stripped). */
export function modelKey(name: string): string {
  const trimmed = name.trim().toLowerCase();
  const slashIdx = trimmed.lastIndexOf("/");
  return slashIdx >= 0 ? trimmed.slice(slashIdx + 1) : trimmed;
}

export type LlmProviderId =
  | "openai"
  | "anthropic"
  | "google"
  | "groq"
  | "mistral"
  | "deepseek"
  | "cohere"
  | "xai"
  | "bedrock";

export interface ProviderModelCatalogEntry {
  id: LlmProviderId;
  label: string;
  suggested: readonly string[];
  known: readonly string[];
}

export const PROVIDER_MODEL_CATALOG: Record<
  LlmProviderId,
  ProviderModelCatalogEntry
> = {
  openai: {
    id: "openai",
    label: "OpenAI",
    suggested: ["gpt-5", "gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini"],
    known: [
      "gpt-5.4",
      "gpt-5.2",
      "gpt-5",
      "gpt-5-mini",
      "gpt-5-nano",
      "gpt-4.1",
      "gpt-4.1-mini",
      "gpt-4.1-nano",
      "gpt-4o",
      "gpt-4o-mini",
      "gpt-4-turbo",
      "gpt-4",
      "gpt-3.5-turbo",
      "o1",
      "o1-mini",
      "o3",
      "o3-mini",
      "o4-mini",
    ],
  },
  anthropic: {
    id: "anthropic",
    label: "Anthropic",
    suggested: [
      "claude-sonnet-4-6",
      "claude-opus-4-6",
      "claude-sonnet-4-5",
      "claude-haiku-4-5",
      "claude-sonnet-4",
    ],
    known: [
      "claude-sonnet-4-6",
      "claude-opus-4-6",
      "claude-sonnet-4-5",
      "claude-opus-4-5",
      "claude-haiku-4-5",
      "claude-sonnet-4",
      "claude-sonnet-4-0",
      "claude-opus-4",
      "claude-opus-4-0",
      "claude-3-7-sonnet",
      "claude-3-7-sonnet-latest",
      "claude-3-5-sonnet",
      "claude-3-5-sonnet-latest",
      "claude-3-5-haiku",
      "claude-3-5-haiku-latest",
    ],
  },
  google: {
    id: "google",
    label: "Google",
    suggested: [
      "gemini-3-pro",
      "gemini-3-flash",
      "gemini-2.5-pro",
      "gemini-2.5-flash",
    ],
    known: [
      "gemini-3-pro",
      "gemini-3-flash",
      "gemini-2.5-pro",
      "gemini-2.5-flash",
      "gemini-2.5-flash-lite",
      "gemini-2.0-flash",
      "gemini-2.0-flash-lite",
      "gemini-1.5-pro",
      "gemini-1.5-flash",
    ],
  },
  groq: {
    id: "groq",
    label: "Groq",
    suggested: [
      "llama-3.3-70b-versatile",
      "llama-3.1-8b-instant",
      "mixtral-8x7b-32768",
    ],
    known: [
      "llama-3.3-70b-versatile",
      "llama-3.1-8b-instant",
      "mixtral-8x7b-32768",
      "llama3-70b-8192",
      "llama3-8b-8192",
      "gemma2-9b-it",
    ],
  },
  mistral: {
    id: "mistral",
    label: "Mistral",
    suggested: [
      "mistral-large-latest",
      "mistral-medium-latest",
      "mistral-small-latest",
      "codestral-latest",
    ],
    known: [
      "mistral-large-latest",
      "mistral-medium-latest",
      "mistral-small-latest",
      "codestral-latest",
      "mistral-large",
      "mistral-medium",
      "mistral-small",
      "ministral-8b-latest",
    ],
  },
  deepseek: {
    id: "deepseek",
    label: "DeepSeek",
    suggested: ["deepseek-chat", "deepseek-reasoner"],
    known: ["deepseek-chat", "deepseek-reasoner", "deepseek-v3", "deepseek-r1"],
  },
  cohere: {
    id: "cohere",
    label: "Cohere",
    suggested: ["command-a-03-2025", "command-r-plus", "command-r"],
    known: [
      "command-a-03-2025",
      "command-r-plus",
      "command-r",
      "command-r-08-2024",
      "command-r-plus-08-2024",
    ],
  },
  xai: {
    id: "xai",
    label: "xAI",
    suggested: ["grok-3", "grok-3-mini", "grok-2"],
    known: ["grok-3", "grok-3-mini", "grok-3-fast", "grok-2", "grok-2-latest"],
  },
  bedrock: {
    id: "bedrock",
    label: "Bedrock",
    suggested: [
      "anthropic.claude-sonnet-4-20250514-v1:0",
      "anthropic.claude-3-5-sonnet-20241022-v2:0",
      "amazon.nova-pro-v1:0",
    ],
    known: [
      "anthropic.claude-sonnet-4-20250514-v1:0",
      "anthropic.claude-3-5-sonnet-20241022-v2:0",
      "anthropic.claude-3-5-haiku-20241022-v1:0",
      "amazon.nova-pro-v1:0",
      "amazon.nova-lite-v1:0",
    ],
  },
};

const ALL_LLM_PROVIDERS = Object.keys(
  PROVIDER_MODEL_CATALOG,
) as LlmProviderId[];

const PROVIDER_ALIASES: Record<string, LlmProviderId> = {
  openai: "openai",
  azure: "openai",
  azure_openai: "openai",
  "azure-openai": "openai",
  anthropic: "anthropic",
  claude: "anthropic",
  google: "google",
  gemini: "google",
  google_genai: "google",
  "google-genai": "google",
  vertex: "google",
  vertex_ai: "google",
  vertexai: "google",
  groq: "groq",
  mistral: "mistral",
  mistralai: "mistral",
  deepseek: "deepseek",
  cohere: "cohere",
  cohere_chat: "cohere",
  xai: "xai",
  "x-ai": "xai",
  bedrock: "bedrock",
  aws_bedrock: "bedrock",
  "aws-bedrock": "bedrock",
};

const DATED_SUFFIX_RE = /-(?:\d{4}-\d{2}-\d{2}|\d{8})$/;

export function normalizeLlmProvider(
  raw: string | null | undefined,
): LlmProviderId | null {
  const key = (raw || "").trim().toLowerCase();
  if (!key) return null;
  return PROVIDER_ALIASES[key] ?? null;
}

export function providerFromModelName(
  model: string | null | undefined,
): LlmProviderId | null {
  const trimmed = (model || "").trim().toLowerCase();
  if (!trimmed) return null;
  const slashIdx = trimmed.indexOf("/");
  if (slashIdx > 0) {
    const prefix = normalizeLlmProvider(trimmed.slice(0, slashIdx));
    if (prefix) return prefix;
  }
  if (/^(gpt-|o1($|-)|o3($|-)|o4($|-)|chatgpt-)/.test(trimmed)) return "openai";
  if (/^claude-/.test(trimmed)) return "anthropic";
  if (/^gemini-/.test(trimmed)) return "google";
  if (/^(mistral-|codestral-|ministral-|pixtral-)/.test(trimmed)) {
    return "mistral";
  }
  if (/^deepseek-/.test(trimmed)) return "deepseek";
  if (/^command-/.test(trimmed)) return "cohere";
  if (/^grok-/.test(trimmed)) return "xai";
  if (/^(anthropic\.|amazon\.nova)/.test(trimmed)) return "bedrock";
  return null;
}

export function providerFromEnvKey(
  envName: string | null | undefined,
): LlmProviderId | null {
  const upper = (envName || "").trim().toUpperCase();
  if (!upper) return null;
  if (/^(AZURE_)?OPENAI_/.test(upper)) return "openai";
  if (/^(ANTHROPIC|CLAUDE)_/.test(upper)) return "anthropic";
  if (
    /^(GEMINI|GOOGLE_GENAI|GOOGLE_API_KEY|GOOGLE_AI|VERTEX_AI|GOOGLE_APPLICATION_CREDENTIALS)/.test(
      upper,
    )
  ) {
    return "google";
  }
  if (/^GROQ_/.test(upper)) return "groq";
  if (/^MISTRAL_/.test(upper)) return "mistral";
  if (/^DEEPSEEK_/.test(upper)) return "deepseek";
  if (/^COHERE_/.test(upper)) return "cohere";
  if (/^XAI_/.test(upper)) return "xai";
  if (/^(AWS_)?BEDROCK_/.test(upper)) return "bedrock";
  return null;
}

export interface ProviderDetectionInput {
  provider?: string | null;
  model?: string | null;
  envNames?: readonly string[];
  storedModelProvider?: string | null;
  storedModelName?: string | null;
}

export function detectedProvidersFor(
  input: ProviderDetectionInput,
): LlmProviderId[] {
  const seen = new Set<LlmProviderId>();
  const add = (id: LlmProviderId | null) => {
    if (id && !seen.has(id)) seen.add(id);
  };
  add(normalizeLlmProvider(input.provider));
  add(normalizeLlmProvider(input.storedModelProvider));
  add(providerFromModelName(input.model));
  add(providerFromModelName(input.storedModelName));
  for (const name of input.envNames ?? []) {
    add(providerFromEnvKey(name));
  }
  return [...seen];
}

export type ProviderModelListMap = Partial<
  Record<LlmProviderId, readonly string[]>
>;

/** Extract provider-grouped model names from an org model-hub catalog payload. */
export function extractCatalogModelsByProvider(
  raw: unknown,
): Partial<Record<LlmProviderId, string[]>> {
  const grouped: Partial<Record<LlmProviderId, string[]>> = {};
  const seenByProvider: Partial<Record<LlmProviderId, Set<string>>> = {};
  const add = (provider: LlmProviderId | null, name: unknown) => {
    if (!provider || typeof name !== "string") return;
    const trimmed = name.trim();
    if (!trimmed) return;
    const key = modelKey(trimmed);
    const seen = (seenByProvider[provider] ??= new Set<string>());
    if (seen.has(key)) return;
    seen.add(key);
    (grouped[provider] ??= []).push(trimmed);
  };

  const rawObj =
    raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
  const resultObj =
    rawObj?.result && typeof rawObj.result === "object"
      ? (rawObj.result as Record<string, unknown>)
      : null;
  const list = Array.isArray(raw)
    ? raw
    : Array.isArray(resultObj?.models)
      ? resultObj.models
      : Array.isArray(rawObj?.result)
        ? rawObj.result
        : Array.isArray(rawObj?.models)
          ? rawObj.models
          : Array.isArray(rawObj?.results)
            ? rawObj.results
            : null;

  if (list) {
    for (const entry of list) {
      if (typeof entry === "string") {
        add(providerFromModelName(entry), entry);
        continue;
      }
      if (!entry || typeof entry !== "object") continue;
      const item = entry as Record<string, unknown>;
      if ("is_available" in item && item.is_available !== true) continue;
      const rawMode =
        (typeof item.type === "string" && item.type) ||
        (typeof item.mode === "string" && item.mode) ||
        "";
      if (rawMode && rawMode.trim().toLowerCase() !== "chat") continue;
      const name =
        (typeof item.model === "string" && item.model) ||
        (typeof item.model_name === "string" && item.model_name) ||
        (typeof item.name === "string" && item.name) ||
        (typeof item.id === "string" && item.id) ||
        "";
      const rawProviders =
        typeof item.providers === "string"
          ? item.providers.trim()
          : Array.isArray(item.providers)
            ? item.providers.find(
                (p): p is string =>
                  typeof p === "string" && p.trim().length > 0,
              ) ?? ""
            : "";
      const explicitProvider =
        rawProviders ||
        (typeof item.provider === "string" && item.provider.trim()) ||
        (typeof item.model_provider === "string" &&
          item.model_provider.trim()) ||
        "";
      const provider = explicitProvider
        ? normalizeLlmProvider(explicitProvider)
        : providerFromModelName(name);
      add(provider, name);
    }
    return grouped;
  }

  if (rawObj) {
    for (const [k, v] of Object.entries(rawObj)) {
      const provider = normalizeLlmProvider(k);
      if (provider && Array.isArray(v)) {
        for (const entry of v) {
          add(provider, entry);
        }
      }
    }
  }
  return grouped;
}

export function suggestedModelsForProviders(
  providers: readonly LlmProviderId[],
  catalogByProvider?: ProviderModelListMap,
): string[] {
  if (providers.length === 0) return [...COMMON_APPROVED_MODELS];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const provider of providers) {
    const orgModels = catalogByProvider?.[provider];
    const source =
      orgModels && orgModels.length > 0
        ? orgModels
        : PROVIDER_MODEL_CATALOG[provider].suggested;
    for (const model of source) {
      const key = modelKey(model);
      if (!seen.has(key)) {
        seen.add(key);
        out.push(model);
      }
    }
  }
  return out;
}

function matchesKnownModelForProvider(
  bareModel: string,
  provider: LlmProviderId,
  catalogByProvider?: ProviderModelListMap,
): boolean {
  const key = modelKey(bareModel);
  const strippedDate = key.replace(DATED_SUFFIX_RE, "");
  const candidates = [
    ...(catalogByProvider?.[provider] ?? []),
    ...PROVIDER_MODEL_CATALOG[provider].known,
  ];
  return candidates.some((known) => {
    const k = modelKey(known);
    return k === key || k === strippedDate;
  });
}

export function unknownModelWarningFor(
  modelName: string,
  providers: readonly LlmProviderId[],
  catalogByProvider?: ProviderModelListMap,
): string | null {
  const trimmed = modelName.trim();
  if (!trimmed) return null;

  const detectedLabels = providers
    .map((p) => PROVIDER_MODEL_CATALOG[p].label)
    .join(", ");

  const slashIdx = trimmed.indexOf("/");
  if (slashIdx > 0) {
    const prefixRaw = trimmed.slice(0, slashIdx);
    const bare = trimmed.slice(slashIdx + 1).trim();
    const prefixProvider = normalizeLlmProvider(prefixRaw);
    if (prefixProvider) {
      const label = PROVIDER_MODEL_CATALOG[prefixProvider].label;
      if (providers.length > 0 && !providers.includes(prefixProvider)) {
        return `"${trimmed}" uses ${label}, which isn't among this agent's detected providers (${detectedLabels}).`;
      }
      if (
        bare &&
        matchesKnownModelForProvider(bare, prefixProvider, catalogByProvider)
      ) {
        return null;
      }
      return `"${trimmed}" is not in the suggested ${label} list.`;
    }
  }

  const targetProviders = providers.length > 0 ? providers : ALL_LLM_PROVIDERS;
  if (
    targetProviders.some((provider) =>
      matchesKnownModelForProvider(trimmed, provider, catalogByProvider),
    )
  ) {
    return null;
  }

  if (providers.length > 0) {
    const otherProvider =
      ALL_LLM_PROVIDERS.find(
        (p) =>
          !providers.includes(p) &&
          matchesKnownModelForProvider(trimmed, p, catalogByProvider),
      ) ||
      (() => {
        const inferred = providerFromModelName(trimmed);
        return inferred && !providers.includes(inferred) ? inferred : null;
      })();
    if (otherProvider) {
      const label = PROVIDER_MODEL_CATALOG[otherProvider].label;
      return `"${trimmed}" uses ${label}, which isn't among this agent's detected providers (${detectedLabels}).`;
    }
    const labels = providers
      .map((p) => PROVIDER_MODEL_CATALOG[p].label)
      .join(" or ");
    return `"${trimmed}" is not in the suggested ${labels} list.`;
  }
  return `"${trimmed}" is not in the suggested model list.`;
}

// Whole credits ($1 each), up to the API's budget_credits maximum.
export const CONSTRAINT_BUDGET_STEPS: readonly number[] = [
  5, 10, 15, 25, 50, 100, 250, 500,
];

export const CONSTRAINT_MINUTE_STEPS: readonly number[] = [
  15, 30, 60, 120, 150, 180, 240, 480, 1440,
];

export const CODE_SOURCES = new Set(["github", "archive"]);
const HOSTED_PLATFORM_SOURCES = new Set([
  "vapi",
  "retell",
  "livekit",
  "livekit_bridge",
  "bland",
  "eleven_labs",
]);

export interface ConstraintAgentLike {
  id?: string;
  name?: string | null;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  model?: string | null;
}

export function isCodeAgentForConstraints(
  agent: ConstraintAgentLike | null | undefined,
): boolean {
  if (!agent) return false;
  if (agent.agentKind === "source") return true;
  return !!agent.source && CODE_SOURCES.has(agent.source);
}

/**
 * Plain reason shown when an agent type cannot be edited by an Epoch yet
 * (hosted platforms, phone, endpoint, MCP). Null for editable code agents.
 */
export function constraintsReadOnlyReason(
  agent: ConstraintAgentLike | null | undefined,
): string | null {
  if (!agent || isCodeAgentForConstraints(agent)) return null;
  const source = (agent.source || agent.provider || "").toLowerCase();
  if (HOSTED_PLATFORM_SOURCES.has(source)) {
    const label = sourceLabel(source);
    return `Built on ${label}, so Epochs can't edit this agent yet. Connect its code repository or upload its code to run Epochs.`;
  }
  if (source === "phone") {
    return "We can only call this phone agent, so Epochs can't edit it.";
  }
  return "We can only call this agent, so Epochs can't edit it.";
}

export function surfacesForAgent(
  agent: ConstraintAgentLike | null | undefined,
): SurfaceDefinition[] {
  const isUpload = agent?.source === "archive";
  return [
    {
      id: "prompt",
      label: "Prompt",
      covers: "Instructions, opening and closing",
      hint: "System prompt, persona rules, and how the agent opens or closes a conversation.",
    },
    {
      id: "tools",
      label: "Tools",
      covers: "Tool descriptions and parameters",
      hint: "Tool instructions, parameter descriptions, and schemas the agent reads.",
    },
    {
      id: "settings",
      label: "Settings",
      covers: "Knowledge, variables, speech and turn-taking",
      hint: "Retrieval settings, variable defaults, and voice or runtime configuration.",
    },
    {
      id: "code",
      label: "Code",
      covers: isUpload
        ? "Checks, parsers, routing and structure — ships as a patch for your upload"
        : "Checks, parsers, routing and structure — ships as a pull request",
      hint: "Agent source files, routing logic, and structural changes outside prompt text.",
    },
  ];
}

export function unavailableSurfaceReasons(
  agent: ConstraintAgentLike | null | undefined,
): Array<{ labels: string[]; why: string }> {
  const rows: Array<{ labels: string[]; why: string }> = [
    {
      labels: ["Skills", "Memory"],
      why: "Epochs can't change this yet",
    },
  ];
  if (!agent || isCodeAgentForConstraints(agent)) {
    return rows;
  }
  const source = (agent.source || agent.provider || "").toLowerCase();
  if (HOSTED_PLATFORM_SOURCES.has(source)) {
    const label = sourceLabel(source);
    rows.unshift({
      labels: ["Prompt", "Tools", "Settings", "Code"],
      why: `Managed on ${label} — connect its code repository or upload its code`,
    });
  } else {
    rows.unshift({
      labels: ["Prompt", "Tools", "Settings", "Code"],
      why: "We can only call this agent",
    });
  }
  return rows;
}

export function normalizeConstraints(
  raw: Partial<AgentEpochConstraints> | null | undefined,
): AgentEpochConstraints {
  if (!raw) return DEFAULT_EPOCH_CONSTRAINTS;
  const surfaceSet = new Set(
    raw.surfaces ?? DEFAULT_EPOCH_CONSTRAINTS.surfaces,
  );
  const approvedModels = raw.model?.approved;
  return {
    surfaces: SURFACE_ORDER.filter((id) => surfaceSet.has(id)),
    locked_paths: Array.isArray(raw.locked_paths) ? raw.locked_paths : [],
    model: {
      mode: raw.model?.mode === "approved" ? "approved" : "locked",
      approved: Array.isArray(approvedModels) ? approvedModels : [],
    },
    budget_credits:
      typeof raw.budget_credits === "number"
        ? raw.budget_credits
        : DEFAULT_EPOCH_CONSTRAINTS.budget_credits,
    max_minutes: typeof raw.max_minutes === "number" ? raw.max_minutes : null,
    cost_margin_pct:
      typeof raw.cost_margin_pct === "number"
        ? raw.cost_margin_pct
        : DEFAULT_EPOCH_CONSTRAINTS.cost_margin_pct,
    reply_latency_margin_pct:
      typeof raw.reply_latency_margin_pct === "number"
        ? raw.reply_latency_margin_pct
        : DEFAULT_EPOCH_CONSTRAINTS.reply_latency_margin_pct,
  };
}

export function isCustomConstraints(c: AgentEpochConstraints): boolean {
  const d = DEFAULT_EPOCH_CONSTRAINTS;
  if (
    c.surfaces.length !== d.surfaces.length ||
    c.surfaces.some((s, i) => s !== d.surfaces[i])
  ) {
    return true;
  }
  if (c.locked_paths.length > 0) return true;
  if (c.model.mode !== d.model.mode || c.model.approved.length > 0) return true;
  if (c.budget_credits !== d.budget_credits) return true;
  if (c.max_minutes !== d.max_minutes) return true;
  if (c.cost_margin_pct !== d.cost_margin_pct) return true;
  if (c.reply_latency_margin_pct !== d.reply_latency_margin_pct) return true;
  return false;
}

export function stepsWithCurrent(
  steps: readonly number[],
  current: number | null | undefined,
): number[] {
  const next = new Set(steps);
  if (typeof current === "number" && current > 0) next.add(current);
  return [...next].sort((a, b) => a - b);
}

export interface ModelOptionsExtra {
  providers?: readonly LlmProviderId[];
  customModels?: readonly string[];
  catalogByProvider?: ProviderModelListMap;
}

export function modelOptionsFor(
  currentModel: string | null | undefined,
  approved: readonly string[],
  extra?: ModelOptionsExtra,
): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  const add = (value: string | null | undefined) => {
    const trimmed = (value || "").trim();
    if (!trimmed) return;
    const key = modelKey(trimmed);
    if (seen.has(key)) return;
    seen.add(key);
    out.push(trimmed);
  };
  add(currentModel);
  suggestedModelsForProviders(
    extra?.providers ?? [],
    extra?.catalogByProvider,
  ).forEach(add);
  approved.forEach(add);
  (extra?.customModels ?? []).forEach(add);
  return out;
}

export function plural(
  n: number,
  singular: string,
  pluralWord?: string,
): string {
  return `${n} ${n === 1 ? singular : pluralWord || `${singular}s`}`;
}
