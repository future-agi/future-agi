function parseIPv4Octets(host) {
  const match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!match) return null;
  const octets = match.slice(1).map(Number);
  return octets.every((n) => n >= 0 && n <= 255) ? octets : null;
}

function isPrivateOrBlockedHost(hostname) {
  const host = String(hostname || "")
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, "")
    .replace(/\.$/, "");
  if (!host) return true;
  if (
    host === "metadata.google.internal" ||
    host === "0.0.0.0" ||
    host === "::"
  ) {
    return true;
  }
  const ipv4 = parseIPv4Octets(host);
  if (ipv4) {
    const [a, b] = ipv4;
    if (a === 10) return true;
    if (a === 192 && b === 168) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    // CGNAT 100.64.0.0/10
    if (a === 100 && b >= 64 && b <= 127) return true;
    return false;
  }
  // IPv6 ULA (fc00::/7) and link-local (fe80::/10)
  if (/^f[cd][0-9a-f]{2}:/.test(host) || /^fe[89ab][0-9a-f]:/.test(host)) {
    return true;
  }
  return false;
}

export function isLoopbackHostname(hostname) {
  const host = String(hostname || "")
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, "")
    .replace(/\.$/, "");
  if (host === "localhost" || host.endsWith(".localhost") || host === "::1") {
    return true;
  }
  const ipv4 = parseIPv4Octets(host);
  return Boolean(ipv4 && ipv4[0] === 127);
}

/**
 * Validates whether a browser OAuth redirect_uri can be used for subscription sign-in.
 * Mirrors gateway isSafeOAuthRedirectURI: allows https on public hosts and http/https
 * on loopback (localhost / 127.0.0.1 / ::1) per RFC 8252 §7.3; rejects plain http on
 * private/LAN/public hosts and non-HTTP schemes.
 */
export function isBrowserOAuthCallbackSupported(uri) {
  const raw = String(uri || "").trim();
  if (!raw) return false;
  try {
    const parsed = new URL(raw);
    const protocol = parsed.protocol.toLowerCase();
    if (protocol !== "https:" && protocol !== "http:") return false;
    if (!parsed.hostname) return false;
    if (isLoopbackHostname(parsed.hostname)) return true;
    if (protocol !== "https:") return false;
    return !isPrivateOrBlockedHost(parsed.hostname);
  } catch {
    return false;
  }
}

export function normalizeOAuthProviderId(provider) {
  const raw = String(provider || "")
    .trim()
    .toLowerCase();
  switch (raw) {
    case "anthropic":
    case "anthropic-oauth":
    case "claude":
    case "claude-oauth":
    case "claude-pro":
    case "claude-max":
      return "anthropic-oauth";
    case "openai":
    case "codex":
    case "chatgpt":
    case "openai-codex":
    case "openai-oidc":
      return "openai-codex";
    case "google":
    case "gemini":
    case "google-oauth":
      return "google-oauth";
    case "github":
    case "github-models":
    case "github-copilot":
      return "github-models";
    case "xai":
    case "grok":
    case "xai-oauth":
      return "xai-oauth";
    case "kimi":
    case "moonshot":
    case "kimi-oauth":
      return "kimi-oauth";
    case "openrouter":
    case "openrouter-oauth":
      return "openrouter-oauth";
    case "qwen":
    case "qwen-oauth":
    case "dashscope":
    case "alibaba":
      return "qwen-oauth";
    case "devin":
    case "cognition":
    case "devin-oauth":
      return "devin-oauth";
    case "meta":
    case "llama":
    case "meta-oauth":
      return "meta-oauth";
    case "azure":
    case "azure-entra":
      return "azure-entra";
    case "custom":
    case "custom-oidc":
      return "custom-oidc";
    default:
      return raw;
  }
}

export function hasSavedOAuthClient(configs, provider) {
  if (!Array.isArray(configs) || configs.length === 0) return false;
  const target = normalizeOAuthProviderId(provider);
  return configs.some((cfg) => {
    if (!cfg || typeof cfg !== "object") return false;
    const cfgProv = normalizeOAuthProviderId(cfg.provider);
    if (cfgProv !== target) return false;
    return (
      Boolean(String(cfg.client_id || "").trim()) || cfg.configured === true
    );
  });
}

export function parseOAuthCallbackInput(rawInput, fallbackState = "") {
  const trimmed = String(rawInput || "").trim();
  if (!trimmed) {
    return { code: "", state: String(fallbackState || "").trim(), error: "" };
  }
  if (/^https?:\/\//i.test(trimmed)) {
    try {
      const parsed = new URL(trimmed);
      const oauthError = String(
        parsed.searchParams.get("error_description") ||
          parsed.searchParams.get("error") ||
          "",
      ).trim();
      const code = String(parsed.searchParams.get("code") || "").trim();
      const state = String(
        parsed.searchParams.get("state") || fallbackState || "",
      ).trim();
      return { code, state, error: oauthError };
    } catch {
      // Fall through to code#state and bare code parsing.
    }
  }
  const hashIdx = trimmed.indexOf("#");
  if (hashIdx > 0) {
    const code = trimmed.slice(0, hashIdx).trim();
    const pastedState = trimmed.slice(hashIdx + 1).trim();
    return {
      code,
      state: pastedState || String(fallbackState || "").trim(),
      error: "",
    };
  }
  return {
    code: trimmed,
    state: String(fallbackState || "").trim(),
    error: "",
  };
}

export function extractPoolError(
  err,
  fallback = "Account pool request failed",
  providerLabel = "",
) {
  const code = String(
    err?.error?.code || err?.response?.data?.error?.code || "",
  ).toLowerCase();
  const raw = String(
    err?.error?.message ||
      err?.response?.data?.error?.message ||
      err?.message ||
      "",
  ).trim();
  // With no gateway message there is no raw string to hide, so the caller's
  // fallback is the right copy for its context.
  if (!raw) return fallback;
  const lowered = raw.toLowerCase();
  const providerPrefix = providerLabel ? `${providerLabel} ` : "This provider ";

  if (
    code === "oauth_client_not_configured" ||
    (lowered.includes("client") &&
      (lowered.includes("not configured") ||
        lowered.includes("no oauth client") ||
        lowered.includes("missing")))
  ) {
    return `${providerPrefix}needs an OAuth client app before signing in. Register an OAuth app and enter its Client ID and secret below.`;
  }
  if (
    code === "oauth_redirect_requires_https" ||
    (lowered.includes("redirect_uri") &&
      (lowered.includes("https") || lowered.includes("public host")))
  ) {
    return "Browser OAuth sign-in requires a public HTTPS HOST_API (or localhost). Open the dashboard over HTTPS, or use Claude or OpenAI Codex manual sign-in.";
  }
  if (lowered.startsWith("invalid input:")) {
    const cleaned = raw.slice("invalid input:".length).trim();
    if (!cleaned) return fallback;
    return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
  }
  if (lowered.startsWith("unsupported provider:")) {
    const cleaned = raw.slice("unsupported provider:".length).trim();
    if (!cleaned) return fallback;
    return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
  }
  return raw || fallback;
}
