// Verified offline brand assets and metadata for AI Gateway BYOK Providers.
// Every `src` / `darkSrc` path resolves to a bundled file under public/.
// Brand accents map to Future AGI DS palette tokens so light & dark modes stay consistent.
import { dsPalette } from "src/theme/ds-tokens";

export const PROVIDER_BRANDS = {
  openai: {
    id: "openai",
    label: "OpenAI",
    src: "/assets/icons/apps/openai.svg",
    darkSrc: "/assets/icons/apps/openai-dark.svg",
    initials: "OA",
    accentToken: "data.2",
  },
  anthropic: {
    id: "anthropic",
    label: "Anthropic",
    src: "/assets/icons/apps/anthropic.svg",
    darkSrc: "/assets/icons/apps/anthropic-dark.svg",
    initials: "AN",
    accentToken: "data.5",
  },
  google: {
    id: "google",
    label: "Google Gemini",
    src: "/assets/icons/apps/google-gemini.svg",
    initials: "GG",
    accentToken: "data.1",
  },
  gemini: {
    id: "google",
    label: "Google Gemini",
    src: "/assets/icons/apps/google-gemini.svg",
    initials: "GG",
    accentToken: "data.1",
  },
  vertex: {
    id: "vertex",
    label: "Google Vertex AI",
    src: "/assets/provider-logos/vertex-ai.png",
    initials: "VX",
    accentToken: "data.1",
  },
  bedrock: {
    id: "bedrock",
    label: "AWS Bedrock",
    src: "/assets/icons/apps/aws.svg",
    initials: "AW",
    accentToken: "data.3",
  },
  aws: {
    id: "bedrock",
    label: "AWS Bedrock",
    src: "/assets/icons/apps/aws.svg",
    initials: "AW",
    accentToken: "data.3",
  },
  azure: {
    id: "azure",
    label: "Azure OpenAI",
    src: "/assets/icons/apps/microsoft-azure.svg",
    initials: "AZ",
    accentToken: "status.info.fg",
  },
  openrouter: {
    id: "openrouter",
    label: "OpenRouter",
    src: "/assets/icons/apps/openrouter.svg",
    initials: "OR",
    accentToken: "data.0",
  },
  xai: {
    id: "xai",
    label: "xAI",
    src: "/assets/icons/apps/vendor-xai.svg",
    darkSrc: "/assets/icons/apps/vendor-xai-dark.svg",
    initials: "XA",
    accentToken: "data.7",
  },
  deepseek: {
    id: "deepseek",
    label: "DeepSeek",
    src: "/assets/icons/apps/deepseek.svg",
    initials: "DS",
    accentToken: "data.1",
  },
  mistral: {
    id: "mistral",
    label: "Mistral",
    src: "/assets/icons/apps/mistral-ai.svg",
    darkSrc: "/assets/icons/apps/mistral-ai-dark.svg",
    initials: "MI",
    accentToken: "data.5",
  },
  groq: {
    id: "groq",
    label: "Groq",
    src: "/assets/icons/apps/groq.svg",
    initials: "GQ",
    accentToken: "status.danger.solid",
  },
  kimi: {
    id: "kimi",
    label: "Kimi / Moonshot AI",
    initials: "KM",
    accentToken: "data.1",
  },
  moonshot: {
    id: "kimi",
    label: "Kimi / Moonshot AI",
    initials: "KM",
    accentToken: "data.1",
  },
  meta: {
    id: "meta",
    label: "Meta Llama",
    src: "/assets/icons/apps/vendor-meta.svg",
    initials: "ML",
    accentToken: "data.1",
  },
  llama: {
    id: "meta",
    label: "Meta Llama",
    src: "/assets/icons/apps/vendor-meta.svg",
    initials: "ML",
    accentToken: "data.1",
  },
  "github-models": {
    id: "github-models",
    label: "GitHub Models",
    initials: "GH",
    accentToken: "text.primary",
  },
  github: {
    id: "github-models",
    label: "GitHub Models",
    initials: "GH",
    accentToken: "text.primary",
  },
  devin: {
    id: "devin",
    label: "Devin / Cognition",
    initials: "DV",
    accentToken: "status.info.fg",
  },
  cognition: {
    id: "devin",
    label: "Devin / Cognition",
    initials: "DV",
    accentToken: "status.info.fg",
  },
  qwen: {
    id: "qwen",
    label: "Qwen / Alibaba DashScope",
    src: "/assets/icons/apps/vendor-qwen.svg",
    initials: "QW",
    accentToken: "data.0",
  },
  dashscope: {
    id: "qwen",
    label: "Qwen / Alibaba DashScope",
    src: "/assets/icons/apps/vendor-qwen.svg",
    initials: "QW",
    accentToken: "data.0",
  },
  cohere: {
    id: "cohere",
    label: "Cohere",
    src: "/icons/settings/cohere.png",
    initials: "CO",
    accentToken: "data.2",
  },
  together: {
    id: "together",
    label: "Together AI",
    src: "/assets/icons/apps/together-ai.svg",
    initials: "TG",
    accentToken: "data.1",
  },
  fireworks: {
    id: "fireworks",
    label: "Fireworks AI",
    src: "/assets/icons/apps/fireworks-ai.svg",
    initials: "FW",
    accentToken: "data.0",
  },
  perplexity: {
    id: "perplexity",
    label: "Perplexity",
    src: "/assets/icons/apps/perplexity.svg",
    initials: "PX",
    accentToken: "data.2",
  },
  ollama: {
    id: "custom",
    label: "Ollama",
    src: "/assets/icons/apps/ollama-mcp.svg",
    initials: "OL",
    accentToken: "data.7",
  },
  custom: {
    id: "custom",
    label: "Custom OpenAI-Compatible",
    initials: "CU",
    accentToken: "data.0",
  },
  vercel: { id: "vercel", label: "Vercel", name: "Vercel", type: "byok" },
  "vercel-ai-gateway": { id: "vercel-ai-gateway", label: "Vercel AI Gateway", name: "Vercel AI Gateway", type: "byok" },
};

export const POPULAR_BYOK_PROVIDERS = [
  { id: "openai", label: "OpenAI" },
  { id: "anthropic", label: "Anthropic" },
  { id: "google", label: "Google" },
  { id: "bedrock", label: "AWS Bedrock" },
  { id: "azure", label: "Azure OpenAI" },
  { id: "openrouter", label: "OpenRouter" },
  { id: "xai", label: "xAI" },
  { id: "deepseek", label: "DeepSeek" },
  { id: "mistral", label: "Mistral" },
  { id: "groq", label: "Groq" },
  { id: "cohere", label: "Cohere" },
  { id: "custom", label: "Custom OpenAI" },
];

export const OFFICIAL_16_PROVIDERS = [
  {
    id: "anthropic",
    name: "Anthropic",
    shortName: "Anthropic",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "anthropic-oauth",
    oauthCta: "Continue with Anthropic OAuth",
    cliCommand: "claude setup-token",
    authBadge: "OAuth · API Key",
    placeholder: "sk-ant-...",
    defaultBase: "https://api.anthropic.com/v1",
    models: [
      "claude-opus-4-5",
      "claude-sonnet-4-5",
      "claude-sonnet-4-20250514",
    ],
  },
  {
    id: "openai",
    name: "OpenAI / Codex",
    shortName: "OpenAI / Codex",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "openai-codex",
    oauthCta: "Sign in with OpenAI Codex",
    authBadge: "OAuth · API Key",
    placeholder: "sk-proj-...",
    defaultBase: "https://api.openai.com/v1",
    models: [
      "gpt-5.4",
      "gpt-5.3-codex",
      "gpt-5.2-codex",
      "gpt-5.1-codex-max",
      "gpt-5.1-codex-mini",
      "o3",
      "o4-mini",
    ],
  },
  {
    id: "google",
    name: "Google Gemini / Vertex AI",
    shortName: "Google Gemini",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "google-oauth",
    oauthCta: "Sign in with Google",
    authBadge: "OAuth · API Key",
    placeholder: "AIza...",
    defaultBase: "https://generativelanguage.googleapis.com/v1beta",
    models: [
      "gemini-2.5-pro",
      "gemini-2.5-flash",
      "gemini-3-pro",
      "gemini-4-pro",
    ],
  },
  {
    id: "github-models",
    name: "GitHub Models",
    shortName: "GitHub Models",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "github-models",
    oauthCta: "Sign in with GitHub",
    authBadge: "OAuth · PAT",
    placeholder: "ghp_... or github_pat_...",
    defaultBase: "https://models.inference.ai.azure.com",
    models: ["openai/gpt-5", "openai/gpt-4.1", "meta/llama-4-maverick"],
  },
  {
    id: "xai",
    name: "xAI (Grok)",
    shortName: "xAI (Grok)",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "xai-oauth",
    oauthCta: "Continue with xAI OAuth",
    authBadge: "OAuth · API Key",
    placeholder: "xai-...",
    defaultBase: "https://api.x.ai/v1",
    models: ["grok-4", "grok-3", "grok-3-mini"],
  },
  {
    id: "kimi",
    name: "Kimi / Moonshot AI",
    shortName: "Kimi / Moonshot",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "kimi-oauth",
    oauthCta: "Continue with Kimi OAuth",
    authBadge: "OAuth · API Key",
    placeholder: "sk-...",
    defaultBase: "https://api.moonshot.ai/v1",
    models: ["kimi-k2", "kimi-k2-thinking", "moonshot-v1-128k"],
  },
  {
    id: "devin",
    name: "Devin / Cognition",
    shortName: "Devin",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "devin-oauth",
    oauthCta: "Continue with Devin OAuth",
    authBadge: "OAuth · API Key",
    placeholder: "apk_user_...",
    defaultBase: "https://api.devin.ai/v1",
    models: ["devin-2.0", "cognition-code-1"],
  },
  {
    id: "meta",
    name: "Meta Llama",
    shortName: "Meta Llama",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "meta-oauth",
    oauthCta: "Continue with Meta OAuth",
    authBadge: "OAuth · API Key",
    placeholder: "LLM|...",
    defaultBase: "https://api.llama.com/v1",
    models: ["llama-4-maverick", "llama-4-scout", "llama-3.3-70b-instruct"],
  },
  {
    id: "deepseek",
    name: "DeepSeek",
    shortName: "DeepSeek",
    authModes: ["api_key"],
    authBadge: "API Key",
    placeholder: "sk-...",
    defaultBase: "https://api.deepseek.com/v1",
    models: ["deepseek-r1", "deepseek-v3", "deepseek-chat"],
  },
  {
    id: "mistral",
    name: "Mistral AI",
    shortName: "Mistral AI",
    authModes: ["api_key"],
    authBadge: "API Key",
    placeholder: "Mistral API key",
    defaultBase: "https://api.mistral.ai/v1",
    models: ["mistral-large-latest", "codestral-latest"],
  },
  {
    id: "groq",
    name: "Groq",
    shortName: "Groq",
    authModes: ["api_key"],
    authBadge: "API Key",
    placeholder: "gsk_...",
    defaultBase: "https://api.groq.com/openai/v1",
    models: ["llama-3.3-70b-versatile", "deepseek-r1-distill-llama-70b"],
  },
  {
    id: "qwen",
    name: "Qwen / Alibaba DashScope",
    shortName: "Qwen",
    authModes: ["api_key"],
    authBadge: "API Key",
    placeholder: "sk-...",
    defaultBase: "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    models: ["qwen3-235b-a22b", "qwen3-coder-plus", "qwen-max"],
  },
  {
    id: "openrouter",
    name: "OpenRouter",
    shortName: "OpenRouter",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "openrouter-oauth",
    authBadge: "OAuth2 · API Key",
    placeholder: "sk-or-...",
    defaultBase: "https://openrouter.ai/api/v1",
    models: ["openrouter/auto", "anthropic/claude-sonnet-4.5", "openai/gpt-5"],
  },
  {
    id: "azure",
    name: "Azure OpenAI / Foundry",
    shortName: "Azure Foundry",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "azure-entra",
    authBadge: "Entra ID · Key",
    placeholder: "Azure API key",
    defaultBase: "https://models.inference.ai.azure.com",
    models: ["gpt-5", "gpt-4.1", "gpt-4o", "o4-mini"],
  },
  {
    id: "bedrock",
    name: "AWS Bedrock",
    shortName: "AWS Bedrock",
    authModes: ["api_key"],
    authBadge: "API Key · IAM",
    placeholder: "Bedrock bearer / IAM key",
    defaultBase: "https://bedrock-runtime.us-east-1.amazonaws.com",
    models: [
      "anthropic.claude-sonnet-4-5-20250929-v1:0",
      "meta.llama4-maverick-17b-instruct-v1:0",
    ],
  },
  {
    id: "custom",
    name: "Custom OIDC / OpenAI-Compatible",
    shortName: "Custom OIDC",
    authModes: ["oauth2", "api_key"],
    oauthProvider: "custom-oidc",
    authBadge: "OIDC · API Key",
    placeholder: "Bearer token or API key",
    defaultBase: "",
    models: ["custom/default"],
  },
];

export const OAUTH_SUBSCRIPTION_PROVIDERS = [
  {
    id: "anthropic",
    name: "Claude (Pro / Max)",
    shortName: "Claude",
    subtitle: "Claude Opus & Sonnet subscriptions",
    tier: "featured",
    oauthProvider: "anthropic-oauth",
    oauthCta: "Sign in with Claude",
    continueLabel: "Continue to Claude sign-in",
    models: [
      "claude-opus-4-5",
      "claude-sonnet-4-5",
      "claude-sonnet-4-20250514",
    ],
  },
  {
    id: "openai",
    name: "OpenAI Codex (ChatGPT Plus / Pro)",
    shortName: "OpenAI Codex",
    subtitle:
      "Use your ChatGPT Plus, Pro, or Team subscription across Future AGI via official Codex OAuth",
    tier: "featured",
    oauthProvider: "openai-codex",
    oauthCta: "Sign in with OpenAI Codex",
    continueLabel: "Sign in with OpenAI Codex",
    models: [
      "gpt-5.4",
      "gpt-5.3-codex",
      "gpt-5.2-codex",
      "gpt-5.1-codex-max",
      "gpt-5.1-codex-mini",
      "o3",
      "o4-mini",
    ],
  },
  {
    id: "google",
    name: "Google Gemini",
    shortName: "Google Gemini",
    subtitle: "Gemini Advanced & Google AI Studio",
    tier: "featured",
    oauthProvider: "google-oauth",
    oauthCta: "Sign in with Google",
    continueLabel: "Continue to Google sign-in",
    models: ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-pro"],
  },
  {
    id: "github",
    name: "GitHub Copilot",
    shortName: "GitHub Copilot",
    subtitle: "Copilot Individual, Business & Enterprise",
    tier: "featured",
    oauthProvider: "github-models",
    oauthCta: "Sign in with GitHub",
    continueLabel: "Continue to GitHub sign-in",
    models: ["openai/gpt-5", "openai/gpt-4.1", "meta/llama-4-maverick"],
  },
  {
    id: "openrouter",
    name: "OpenRouter OAuth",
    shortName: "OpenRouter",
    subtitle: "PKCE OAuth across OpenRouter models",
    tier: "more",
    oauthProvider: "openrouter-oauth",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to OpenRouter sign-in",
    models: ["openrouter/auto", "anthropic/claude-sonnet-4.5", "openai/gpt-5"],
  },
  {
    id: "xai",
    name: "xAI Grok",
    shortName: "xAI Grok",
    subtitle: "xAI / SuperGrok OAuth subscription",
    tier: "more",
    oauthProvider: "xai-oauth",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to xAI sign-in",
    models: ["grok-4.7", "grok-4.6", "grok-4.5"],
  },
  {
    id: "kimi",
    name: "Kimi",
    shortName: "Kimi",
    subtitle: "Moonshot AI OAuth subscription",
    tier: "more",
    oauthProvider: "kimi-oauth",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to Kimi sign-in",
    models: ["kimi-k2", "kimi-k2-thinking", "moonshot-v1-128k"],
  },
  {
    id: "qwen",
    name: "Qwen OAuth",
    shortName: "Qwen",
    subtitle: "Qwen / Alibaba OAuth session",
    tier: "more",
    oauthProvider: "qwen-oauth",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to Qwen sign-in",
    models: ["qwen3-235b-a22b", "qwen3-coder-plus", "qwen-max"],
  },
  {
    id: "devin",
    name: "Devin",
    shortName: "Devin",
    subtitle: "Cognition / Devin OAuth account",
    tier: "more",
    oauthProvider: "devin-oauth",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to Devin sign-in",
    models: ["devin-2.0", "cognition-code-1"],
  },
  {
    id: "meta",
    name: "Meta",
    shortName: "Meta",
    subtitle: "Meta Llama OAuth subscription",
    tier: "more",
    oauthProvider: "meta-oauth",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to Meta sign-in",
    models: ["llama-4-maverick", "llama-4-scout", "llama-3.3-70b-instruct"],
  },
  {
    id: "azure",
    name: "Azure Entra ID",
    shortName: "Azure Entra ID",
    subtitle: "Microsoft Entra ID OIDC SSO",
    tier: "more",
    oauthProvider: "azure-entra",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to Azure Entra ID sign-in",
    models: ["gpt-5", "gpt-4.1", "gpt-4o", "o4-mini"],
  },
  {
    id: "custom",
    name: "Custom OIDC",
    shortName: "Custom OIDC",
    subtitle: "Enterprise OAuth2 / OIDC identity provider",
    tier: "more",
    oauthProvider: "custom-oidc",
    oauthCta: "Connect via OAuth",
    continueLabel: "Continue to Custom OIDC sign-in",
    models: ["custom/default"],
  },
];

export const FEATURED_OAUTH_PROVIDERS = OAUTH_SUBSCRIPTION_PROVIDERS.filter(
  (p) => p.tier === "featured",
);

export const MORE_OAUTH_PROVIDERS = OAUTH_SUBSCRIPTION_PROVIDERS.filter(
  (p) => p.tier === "more",
);

export function oauthProviderMetaFor(providerId) {
  const key = String(providerId || "")
    .trim()
    .toLowerCase();
  if (key === "github-models") {
    return OAUTH_SUBSCRIPTION_PROVIDERS.find((p) => p.id === "github");
  }
  if (
    key === "codex" ||
    key === "chatgpt" ||
    key === "openai-codex" ||
    key === "openai-oidc"
  ) {
    return OAUTH_SUBSCRIPTION_PROVIDERS.find((p) => p.id === "openai");
  }
  return (
    OAUTH_SUBSCRIPTION_PROVIDERS.find(
      (p) => p.id === key || p.oauthProvider === key,
    ) || null
  );
}

export const SHARED_BYOK_SURFACES = ["Gateway", "Evals", "Prompts", "Agents"];

export function providerBrandFor(name, apiFormat) {
  const key = String(name || "")
    .trim()
    .toLowerCase();
  if (PROVIDER_BRANDS[key]) return PROVIDER_BRANDS[key];
  const matched = Object.keys(PROVIDER_BRANDS).find(
    (k) => k !== "custom" && key.includes(k),
  );
  if (matched) return PROVIDER_BRANDS[matched];
  if (apiFormat && PROVIDER_BRANDS[String(apiFormat).toLowerCase()]) {
    return PROVIDER_BRANDS[String(apiFormat).toLowerCase()];
  }
  return null;
}

export function providerBrandSrc(brand, mode = "light") {
  if (!brand) return null;
  if (mode === "dark" && brand.darkSrc) return brand.darkSrc;
  return brand.src || null;
}

export function providerBrandAccent(brand, modeOrTheme = "light") {
  if (!brand?.accentToken) return undefined;
  const pal =
    typeof modeOrTheme === "object" && modeOrTheme?.palette
      ? modeOrTheme.palette
      : dsPalette(modeOrTheme === "dark" ? "dark" : "light");
  const token = brand.accentToken;
  if (token.startsWith("data.")) {
    const idx = Number(token.slice(5));
    const arr = Array.isArray(pal.data) ? pal.data : dsPalette(pal.mode).data;
    return arr[((idx % arr.length) + arr.length) % arr.length];
  }
  const parts = token.split(".");
  let cur = pal;
  for (const part of parts) {
    cur = cur?.[part];
  }
  if (typeof cur === "string") return cur;
  let fallback = dsPalette(pal.mode);
  for (const part of parts) {
    fallback = fallback?.[part];
  }
  return typeof fallback === "string" ? fallback : undefined;
}

// Omega OSS 1.0 CLI `omega login` supported vendors and flags
// (omega packages/cli/src/auth-command.ts + connect/vendor-metadata.ts).
// No `omega login` command prints a subscription token for the account pool:
// `omega login claude` stores an Anthropic Console API key, and
// `omega login claude-code` uses the local Claude Code sign-in without
// printing a token. So OAUTH_SUBSCRIPTION_PROVIDERS omit `cliCommand`, and the
// "Connect via Terminal / CLI" section stays hidden until a real handoff ships.
export const OMEGA_CLI_SUPPORTED_VENDORS = Object.freeze([
  "openai",
  "codex",
  "anthropic",
  "claude",
  "google",
  "xai",
  "moonshot",
  "kimi",
]);

export const OMEGA_CLI_SUPPORTED_LOGIN_FLAGS = Object.freeze([
  "--key",
  "--api-key",
  "--reuse",
  "--oauth",
  "--yes",
  "--pair",
  "--help",
]);

// Vendor CLI commands that print a subscription OAuth token to paste into the
// pool dialog. Matched exactly (no extra arguments or flags).
export const VENDOR_CLI_SUBSCRIPTION_TOKEN_COMMANDS = Object.freeze([
  "claude setup-token",
]);

export function isSupportedOmegaCliLoginCommand(command) {
  if (typeof command !== "string") return false;
  const parts = command.trim().split(/\s+/);
  if (VENDOR_CLI_SUBSCRIPTION_TOKEN_COMMANDS.includes(parts.join(" "))) {
    return true;
  }
  if (parts.length < 3 || parts[0] !== "omega" || parts[1] !== "login") {
    return false;
  }
  const vendor = parts[2];
  if (!OMEGA_CLI_SUPPORTED_VENDORS.includes(vendor)) return false;
  for (const token of parts.slice(3)) {
    if (token.startsWith("-")) {
      const flag = token.split("=")[0];
      if (!OMEGA_CLI_SUPPORTED_LOGIN_FLAGS.includes(flag)) return false;
    }
  }
  return true;
}
