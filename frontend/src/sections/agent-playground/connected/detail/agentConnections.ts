import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { sourceLabel } from "src/sections/common/agents/connectedAgentLabels";

export type ConnectionAgentCategory =
  | "hosted"
  | "github"
  | "upload"
  | "phone"
  | "mcp"
  | "endpoint";

export type MoveChannel = "voice" | "chat";

export interface MovePlatformOption {
  id: string;
  apiProvider: string;
  name: string;
  logoId: string;
  icon: string;
  idLabel: string;
  idPlaceholder: string;
  keyLabel: string;
  isLiveKit?: boolean;
}

export interface ConnectionAgent {
  id: string;
  name: string;
  agentType?: string | null;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  assistantId?: string | null;
  apiKey?: string | null;
  websocketUrl?: string | null;
  livekitUrl?: string | null;
  livekitAgentName?: string | null;
  livekitApiKey?: string | null;
  contactNumber?: string | null;
  inbound?: boolean | null;
  targetSpeaksFirst?: boolean | null;
  createdAt?: string | null;
  activeVersionId?: string | null;
  activeVersionNumber?: number | null;
  versionCount?: number;
  environmentCount?: number;
  testedByEnvironment?: boolean;
  observabilityEnabled?: boolean;
  observeProject?: {
    id: string;
    name: string;
    hasTraces?: boolean | null;
  } | null;
  managedBy?: { id: string; name: string } | null;
  managedByEnvironment?: boolean;
  sourceCheckedAt?: string | null;
  sourceCheckIntervalSeconds?: number | null;
}

export interface ConnectionVersion {
  id?: string;
  label?: string;
  apiKey?: string | null;
  source?: {
    kind?: string;
    repository?: string;
    ref?: string;
    commit_sha?: string;
    subfolder?: string;
    archive_artifact_id?: string;
  } | null;
  config?: {
    provider?: string;
    assistant_id?: string;
    livekit_url?: string;
    livekit_agent_name?: string;
    livekit_api_key?: string;
    contact_number?: string;
    inbound?: boolean;
    target_speaks_first?: boolean;
  } | null;
}

const HOSTED_PROVIDERS = new Set([
  "vapi",
  "retell",
  "retell_chat",
  "bland",
  "livekit",
  "livekit_bridge",
]);

const PROVIDER_DISPLAY_NAMES: Record<string, string> = {
  vapi: "Vapi",
  retell: "Retell AI",
  retell_chat: "Retell AI",
  bland: "Bland.ai",
  livekit: "LiveKit",
  livekit_bridge: "LiveKit",
  github: "GitHub",
  archive: "Code upload",
  phone: "Phone",
  mcp: "MCP",
};

const PROVIDER_KEY_ALIASES: Record<string, string> = {
  vapi: "VAPI_API_KEY",
  bland: "VAPI_API_KEY",
  retell: "RETELL_API_KEY",
  retell_chat: "RETELL_API_KEY",
  livekit: "LIVEKIT_API_KEY",
  livekit_bridge: "LIVEKIT_API_KEY",
};

export const LIVE_MOVE_PLATFORMS_BY_CHANNEL: Record<
  MoveChannel,
  MovePlatformOption[]
> = {
  voice: [
    {
      id: "vapi",
      apiProvider: "vapi",
      name: "Vapi",
      logoId: "vapi",
      icon: "solar:phone-calling-rounded-linear",
      idLabel: "Assistant ID",
      idPlaceholder: "asst_9f2c…",
      keyLabel: "Vapi API key",
    },
    {
      id: "retell",
      apiProvider: "retell",
      name: "Retell AI",
      logoId: "retell",
      icon: "solar:microphone-3-linear",
      idLabel: "Agent ID",
      idPlaceholder: "agent_9f2c…",
      keyLabel: "Retell API key",
    },
    {
      id: "livekit",
      apiProvider: "livekit_bridge",
      name: "LiveKit",
      logoId: "livekit",
      icon: "solar:server-minimalistic-linear",
      idLabel: "LiveKit agent name",
      idPlaceholder: "returns-line-agent",
      keyLabel: "LiveKit API key",
      isLiveKit: true,
    },
  ],
  chat: [
    {
      id: "retell_chat",
      apiProvider: "retell_chat",
      name: "Retell AI",
      logoId: "retell_chat",
      icon: "solar:chat-round-line-linear",
      idLabel: "Chat agent ID",
      idPlaceholder: "agent_9f2c…",
      keyLabel: "Retell API key",
    },
  ],
};

export function normalizePlatformId(
  provider?: string | null,
  source?: string | null,
): string {
  const raw = String(provider || source || "")
    .trim()
    .toLowerCase();
  if (raw === "livekit_bridge") return "livekit";
  return raw;
}

export function isLiveKitProvider(provider?: string | null): boolean {
  const normalized = normalizePlatformId(provider);
  return normalized === "livekit";
}

export function providerDisplayName(provider?: string | null): string {
  const key = String(provider || "")
    .trim()
    .toLowerCase();
  if (!key) return "its platform";
  return PROVIDER_DISPLAY_NAMES[key] || sourceLabel(key);
}

export function providerKeyAlias(provider?: string | null): string | null {
  const key = String(provider || "")
    .trim()
    .toLowerCase();
  return PROVIDER_KEY_ALIASES[key] ?? null;
}

export function agentChannel(agent: ConnectionAgent): MoveChannel {
  const provider = String(agent.provider || agent.source || "").toLowerCase();
  if (provider === "retell_chat" || agent.agentType === "text") return "chat";
  return "voice";
}

export function connectionCategoryOf(
  agent: ConnectionAgent,
): ConnectionAgentCategory {
  const src = String(agent.source || "").toLowerCase();
  const provider = String(agent.provider || "").toLowerCase();
  if (src === "github") return "github";
  if (src === "archive") return "upload";
  if (agent.agentKind === "source") {
    return src === "archive" ? "upload" : "github";
  }
  if (HOSTED_PROVIDERS.has(provider) || HOSTED_PROVIDERS.has(src)) {
    return "hosted";
  }
  if (src === "mcp" || provider === "mcp") return "mcp";
  if (
    src === "phone" ||
    (Boolean(agent.contactNumber) && !agent.websocketUrl && provider !== "mcp")
  ) {
    return "phone";
  }
  return "endpoint";
}

export function isHostedPlatformAgent(agent: ConnectionAgent): boolean {
  return connectionCategoryOf(agent) === "hosted";
}

export function currentHostedTargetId(
  agent: ConnectionAgent,
  version?: ConnectionVersion | null,
): string {
  const provider = agent.provider || agent.source;
  if (isLiveKitProvider(provider)) {
    return (
      agent.livekitAgentName ||
      version?.config?.livekit_agent_name ||
      agent.assistantId ||
      ""
    ).trim();
  }
  return (agent.assistantId || version?.config?.assistant_id || "").trim();
}

export function currentHostedMaskedKey(
  agent: ConnectionAgent,
  version?: ConnectionVersion | null,
): string | null {
  const provider = agent.provider || agent.source;
  if (isLiveKitProvider(provider)) {
    const lk = agent.livekitApiKey || version?.config?.livekit_api_key || null;
    return lk && lk.trim() ? lk.trim() : null;
  }
  const key = version?.apiKey || agent.apiKey || null;
  return key && key.trim() ? key.trim() : null;
}

export function currentEndpointMaskedKey(
  agent: ConnectionAgent,
  version?: ConnectionVersion | null,
): string | null {
  const key = version?.apiKey || agent.apiKey || null;
  return key && key.trim() ? key.trim() : null;
}

const DEFAULT_ENDPOINT_PORTS: Record<string, string> = {
  "http:": "80",
  "https:": "443",
  "ws:": "80",
  "wss:": "443",
};

const authorityOf = (raw: string): string => {
  const withoutScheme = raw.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "");
  return withoutScheme.split(/[/?#]/, 1)[0] ?? "";
};

const effectiveEndpointPort = (parsed: URL): string =>
  parsed.port || DEFAULT_ENDPOINT_PORTS[parsed.protocol] || "";

export function isSameEndpointOrigin(
  currentUrl?: string | null,
  nextUrl?: string | null,
): boolean {
  const first = String(currentUrl || "").trim();
  const second = String(nextUrl || "").trim();
  if (!first || !second) return false;
  if (first === second) return true;
  if (first.includes("\\") || second.includes("\\")) return false;
  if (authorityOf(first).includes("@") || authorityOf(second).includes("@")) {
    return false;
  }
  try {
    const a = new URL(first);
    const b = new URL(second);
    if (!a.hostname || !b.hostname) return false;
    return (
      a.protocol === b.protocol &&
      a.hostname === b.hostname &&
      effectiveEndpointPort(a) === effectiveEndpointPort(b)
    );
  } catch {
    return false;
  }
}

export function isEndpointKeyReentryError(error: unknown): boolean {
  return /enter the api key again/i.test(errorMessage(error, ""));
}

export function isValidEndpointUrl(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed) return false;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

export function moveSecretValues(
  platform: MovePlatformOption,
  {
    apiKey,
    apiSecret,
    livekitUrl,
  }: { apiKey: string; apiSecret: string; livekitUrl: string },
): Record<string, string> | undefined {
  const values: Record<string, string> = {};
  if (platform.isLiveKit) {
    if (livekitUrl.trim()) values.LIVEKIT_URL = livekitUrl.trim();
    if (apiKey.trim()) values.LIVEKIT_API_KEY = apiKey.trim();
    if (apiSecret.trim()) values.LIVEKIT_API_SECRET = apiSecret.trim();
  } else {
    const alias = providerKeyAlias(platform.apiProvider);
    if (alias && apiKey.trim()) {
      values[alias] = apiKey.trim();
    }
  }
  return Object.keys(values).length > 0 ? values : undefined;
}
