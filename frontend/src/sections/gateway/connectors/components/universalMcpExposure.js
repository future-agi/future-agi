import { catalogTag } from "../../mcp/virtual/virtualServers";
import { API_KEY_ENV } from "../../models/snippets";
import {
  clientInstalls,
  isPlaceholderGatewayUrl,
} from "../../mcp/connect/clientInstalls";
import { SLUG_PATTERN } from "../../mcp/virtual/virtualServers";
import { PLACEHOLDER_BASE_URL } from "../../utils/snippetBaseUrl";
import { accessDefaultOf } from "../../settings/mcpAccessRules";

// Resolves effective MCP tool exposure for UniversalMcpModal matching
// agentcc-gateway/internal/tenant/config_mcp.go (MCPDefaultVirtualServer)
// and hook_list_toolset.go (search mode meta-tools + include/exclude/access rules):
//   1. Key-bound virtual server (lowest slug whose access.keys contains keyID)
//   2. Org-default virtual server (lowest slug with access.default_for_org === true)
//   3. Compatibility view: enabled org servers WITHOUT catalog_ref (sorted)

export const SEARCH_MODE_META_TOOL_COUNT = 3;

function normalizeStringList(value) {
  if (!Array.isArray(value)) return [];
  const seen = new Set();
  const out = [];
  for (const item of value) {
    if (typeof item !== "string") continue;
    const trimmed = item.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

function globToRegExp(pattern) {
  const escaped = String(pattern)
    .replace(/[.+^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*");
  return new RegExp(`^${escaped}$`);
}

function matchesAnyPattern(candidate, patterns) {
  for (const raw of patterns) {
    if (!raw) continue;
    if (globToRegExp(raw).test(candidate)) return true;
  }
  return false;
}

function extractToolNames(rawTools) {
  if (!Array.isArray(rawTools)) return null;
  const names = [];
  for (const item of rawTools) {
    if (typeof item === "string" && item.trim()) {
      names.push(item.trim());
    } else if (
      item &&
      typeof item === "object" &&
      typeof item.name === "string" &&
      item.name.trim()
    ) {
      names.push(item.name.trim());
    }
  }
  return names;
}

function buildServerMetadataMap(mcpConfig, connectedApps = []) {
  const counts = new Map();
  const toolLists = new Map();
  const servers = mcpConfig?.servers || {};

  for (const app of connectedApps) {
    if (!app || typeof app !== "object") continue;
    const rawCount = app.toolCount ?? app.tool_count;
    const hasKnownCount =
      rawCount !== null &&
      rawCount !== undefined &&
      rawCount !== "" &&
      Number.isFinite(Number(rawCount)) &&
      Number(rawCount) >= 0;
    const toolCount = hasKnownCount ? Number(rawCount) : null;
    const appToolNames = extractToolNames(app.tools);

    const ids = new Set();
    if (typeof app.serverId === "string" && app.serverId.trim()) {
      ids.add(app.serverId.trim());
    }
    if (Array.isArray(app.serverIds)) {
      for (const sid of app.serverIds) {
        if (typeof sid === "string" && sid.trim()) ids.add(sid.trim());
      }
    }
    if (Array.isArray(app.servers)) {
      for (const srv of app.servers) {
        const sid = typeof srv === "string" ? srv : srv?.id;
        if (typeof sid === "string" && sid.trim()) ids.add(sid.trim());
      }
    }
    if (typeof app.id === "string" && app.id.trim()) {
      ids.add(app.id.trim());
    }
    for (const id of ids) {
      if (!counts.has(id) || counts.get(id) === null) {
        counts.set(id, toolCount);
      }
      if (appToolNames && !toolLists.has(id)) {
        toolLists.set(id, appToolNames);
      }
    }
  }

  for (const [id, srv] of Object.entries(servers)) {
    if (!srv || typeof srv !== "object") continue;
    const srvTools = extractToolNames(srv.tools);
    if (srvTools) {
      toolLists.set(id, srvTools);
      counts.set(id, srvTools.length);
    } else if (
      srv.tool_count !== null &&
      srv.tool_count !== undefined &&
      Number.isFinite(Number(srv.tool_count)) &&
      Number(srv.tool_count) >= 0
    ) {
      counts.set(id, Number(srv.tool_count));
    } else if (!counts.has(id)) {
      counts.set(id, null);
    }
  }

  return { counts, toolLists };
}

function collectMatchingRules(access, selectedKeyId) {
  const rules = Array.isArray(access?.rules) ? access.rules : [];
  const allowSets = [];
  const denyPatterns = [];
  for (const rule of rules) {
    if (!rule || typeof rule !== "object") continue;
    const match = rule.match;
    if (match && typeof match === "object") {
      const keyIds = normalizeStringList(match.key_ids);
      if (keyIds.length > 0) {
        if (!selectedKeyId || !keyIds.includes(selectedKeyId)) continue;
      }
      const agentIds = normalizeStringList(match.agent_ids);
      if (agentIds.length > 0) continue;
    }
    const allow = normalizeStringList(rule.allow);
    if (allow.length > 0) allowSets.push(allow);
    const deny = normalizeStringList(rule.deny);
    if (deny.length > 0) denyPatterns.push(...deny);
  }
  return { allowSets, denyPatterns };
}

function computeVirtualServerToolCount(
  entry,
  activeMembers,
  meta,
  selectedKeyId,
) {
  const discoveryMode = String(entry.mode || "direct")
    .trim()
    .toLowerCase();
  if (discoveryMode === "search" || discoveryMode === "router") {
    return { toolCount: SEARCH_MODE_META_TOOL_COUNT, discoveryMode: "search" };
  }

  const explicitRaw = entry.tool_count;
  if (
    explicitRaw !== null &&
    explicitRaw !== undefined &&
    Number.isFinite(Number(explicitRaw)) &&
    Number(explicitRaw) >= 0
  ) {
    return { toolCount: Number(explicitRaw), discoveryMode: "direct" };
  }

  const includePatterns = normalizeStringList(entry.tools?.include);
  const excludePatterns = normalizeStringList(entry.tools?.exclude);
  const { allowSets, denyPatterns } = collectMatchingRules(
    entry.access,
    selectedKeyId,
  );
  const hasFilters =
    includePatterns.length > 0 ||
    excludePatterns.length > 0 ||
    allowSets.length > 0 ||
    denyPatterns.length > 0;

  if (activeMembers.length === 0) {
    return { toolCount: 0, discoveryMode: "direct" };
  }

  // An override can hide a tool; whether the counts include it is not known.
  if (Object.values(entry.overrides || {}).some((o) => o?.hidden === true)) {
    return { toolCount: null, discoveryMode: "direct" };
  }

  if (hasFilters) {
    // Only compute an exact filtered count if every active member has an explicit tool name list.
    const allHaveLists = activeMembers.every((id) => meta.toolLists.has(id));
    if (!allHaveLists) {
      return { toolCount: null, discoveryMode: "direct" };
    }
    let matched = 0;
    for (const memberId of activeMembers) {
      const baseServer = memberId.split("@")[0];
      const names = meta.toolLists.get(memberId) || [];
      for (const toolName of names) {
        const qualified = `${memberId}/${toolName}`;
        const baseQualified = `${baseServer}/${toolName}`;
        const candidates =
          baseQualified !== qualified
            ? [qualified, baseQualified]
            : [qualified];

        if (
          includePatterns.length > 0 &&
          !candidates.some((c) => matchesAnyPattern(c, includePatterns))
        ) {
          continue;
        }
        if (
          excludePatterns.length > 0 &&
          candidates.some((c) => matchesAnyPattern(c, excludePatterns))
        ) {
          continue;
        }
        if (
          allowSets.length > 0 &&
          !allowSets.every((patterns) =>
            candidates.some((c) => matchesAnyPattern(c, patterns)),
          )
        ) {
          continue;
        }
        if (
          denyPatterns.length > 0 &&
          candidates.some((c) => matchesAnyPattern(c, denyPatterns))
        ) {
          continue;
        }
        matched += 1;
      }
    }
    return { toolCount: matched, discoveryMode: "direct" };
  }

  let total = 0;
  for (const memberId of activeMembers) {
    const count = meta.counts.get(memberId);
    if (count === null || count === undefined) {
      return { toolCount: null, discoveryMode: "direct" };
    }
    total += count;
  }
  return { toolCount: total, discoveryMode: "direct" };
}

function getActiveMembers(memberIds, mcpConfig, meta) {
  const servers = mcpConfig?.servers || {};
  const hasServersMap = Object.keys(servers).length > 0;
  const active = [];
  for (const memberId of memberIds) {
    const srv = servers[memberId];
    if (srv && srv.enabled === false) continue;
    if (hasServersMap && !srv && !meta.counts.has(memberId)) continue;
    active.push(memberId);
  }
  return active;
}

export function listVirtualServerOptions(
  mcpConfig,
  connectedApps = [],
  selectedKeyId = "",
) {
  const raw = mcpConfig?.virtual_servers;
  if (!raw || typeof raw !== "object") return [];
  const meta = buildServerMetadataMap(mcpConfig, connectedApps);
  const slugs = Object.keys(raw).sort();

  return slugs
    .map((slug) => {
      const entry = raw[slug];
      if (!entry || typeof entry !== "object") return null;
      const members = normalizeStringList(entry.members);
      const boundKeys = normalizeStringList(entry.access?.keys);
      const isDefaultForOrg = entry.access?.default_for_org === true;
      const activeMembers = getActiveMembers(members, mcpConfig, meta);
      const { toolCount, discoveryMode } = computeVirtualServerToolCount(
        entry,
        activeMembers,
        meta,
        selectedKeyId,
      );

      return {
        slug,
        title:
          typeof entry.title === "string" && entry.title.trim()
            ? entry.title.trim()
            : slug,
        endpointPath: `/mcp/v/${encodeURIComponent(slug)}`,
        members,
        memberCount: activeMembers.length,
        toolCount,
        discoveryMode,
        boundKeys,
        isDefaultForOrg,
      };
    })
    .filter(Boolean);
}

export function resolveEffectiveMcpEndpoint({
  mcpConfig,
  selectedKeyId = "",
  selectedVirtualSlug = "",
  connectedApps = [],
}) {
  const cleanKeyId =
    typeof selectedKeyId === "string" ? selectedKeyId.trim() : "";
  const virtualServerOptions = listVirtualServerOptions(
    mcpConfig,
    connectedApps,
    cleanKeyId,
  );
  const cleanSelectedSlug =
    typeof selectedVirtualSlug === "string" ? selectedVirtualSlug.trim() : "";

  if (cleanSelectedSlug) {
    const chosen = virtualServerOptions.find(
      (item) => item.slug === cleanSelectedSlug,
    );
    if (chosen) {
      return {
        mode: "virtual_endpoint",
        endpointPath: chosen.endpointPath,
        virtualServer: chosen,
        effectiveTools: chosen.toolCount,
        effectiveServerCount: chosen.memberCount,
        virtualServerOptions,
      };
    }
  }

  // 1. Key-bound virtual server (lowest slug wins, matching MCPDefaultVirtualServer).
  if (cleanKeyId) {
    const keyBound = virtualServerOptions.find((item) =>
      item.boundKeys.includes(cleanKeyId),
    );
    if (keyBound) {
      return {
        mode: "key_bound",
        endpointPath: "/mcp",
        virtualServer: keyBound,
        effectiveTools: keyBound.toolCount,
        effectiveServerCount: keyBound.memberCount,
        virtualServerOptions,
      };
    }
  }

  // 2. Org-default virtual server (lowest slug wins).
  const orgDefault = virtualServerOptions.find((item) => item.isDefaultForOrg);
  if (orgDefault) {
    return {
      mode: "org_default",
      endpointPath: "/mcp",
      virtualServer: orgDefault,
      effectiveTools: orgDefault.toolCount,
      effectiveServerCount: orgDefault.memberCount,
      virtualServerOptions,
    };
  }

  // 3. Compat view: enabled org servers without catalog_ref (sorted), served
  // only while the organization's access default is "allow"; with none saved
  // it is deny (MCPAccess, config_mcp.go).
  const servers = mcpConfig?.servers || {};
  const meta = buildServerMetadataMap(mcpConfig, connectedApps);
  const compatMembers = Object.keys(servers)
    .sort()
    .filter((id) => {
      const srv = servers[id];
      if (!srv || typeof srv !== "object") return false;
      if (srv.enabled === false) return false;
      return !catalogTag(srv);
    });

  const deniedByDefault =
    compatMembers.length > 0 && accessDefaultOf(mcpConfig) === "deny";

  let effectiveTools = 0;
  for (const memberId of deniedByDefault ? [] : compatMembers) {
    const count = meta.counts.get(memberId);
    if (count === null || count === undefined) {
      effectiveTools = null;
      break;
    }
    effectiveTools += count;
  }

  return {
    mode: "compat",
    endpointPath: "/mcp",
    virtualServer: null,
    deniedByDefault,
    effectiveTools,
    effectiveServerCount: deniedByDefault ? 0 : compatMembers.length,
    virtualServerOptions,
  };
}

const PLACEHOLDER_MCP_ORIGIN = PLACEHOLDER_BASE_URL.replace(/\/v1\/?$/, "");

export function buildMcpEndpointUrl(baseUrl, virtualServerSlug = "") {
  const raw =
    typeof baseUrl === "string"
      ? baseUrl
      : typeof baseUrl?.url === "string"
        ? baseUrl.url
        : "";
  const clean = (raw.trim() || PLACEHOLDER_MCP_ORIGIN)
    .replace(/\/+$/, "")
    .replace(/\/v1$/i, "")
    .replace(/\/mcp(?:\/v\/[^/]+|\/universal)?$/i, "");
  const slug =
    typeof virtualServerSlug === "string" ? virtualServerSlug.trim() : "";
  if (slug) {
    return `${clean}/mcp/v/${encodeURIComponent(slug)}`;
  }
  return `${clean}/mcp`;
}

export function buildUniversalMcpUrl(baseUrl) {
  return buildMcpEndpointUrl(baseUrl);
}

// The gateway's OAuth 2.1 authorization server publishes its endpoints in
// RFC 8414 metadata (agentcc/mcp_oauth/metadata.py). Only plain http(s) URLs
// are used, so nothing else is pasted into a shell command.
function shellSafeHttpUrl(value) {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  if (!trimmed || /["'`$\\\s]/.test(trimmed)) return "";
  try {
    const url = new URL(trimmed);
    return url.protocol === "https:" || url.protocol === "http:" ? trimmed : "";
  } catch {
    return "";
  }
}

export function omegaOAuthEndpoints(oauth) {
  const metadata = oauth?.metadata;
  const authorize = shellSafeHttpUrl(metadata?.authorization_endpoint);
  const token = shellSafeHttpUrl(metadata?.token_endpoint);
  if (!authorize || !token) return null;
  return {
    authorize,
    token,
    registration: shellSafeHttpUrl(metadata?.registration_endpoint),
  };
}

// A registered client ID (an RFC 7591 random string, or a client ID metadata
// document URL) goes into a quoted shell argument: refuse anything that could
// leave the quotes or expand (no `!`, which is shell history expansion).
const OMEGA_CLIENT_ID_PATTERN = /^[A-Za-z0-9._~:/?#@&*+,;=%-]{1,512}$/;

export function validOmegaClientId(value) {
  const trimmed = typeof value === "string" ? value.trim() : "";
  return OMEGA_CLIENT_ID_PATTERN.test(trimmed) ? trimmed : "";
}

// Omega CLI listens on http://127.0.0.1:<any port>/callback during
// `omega mcp login`; the gateway matches a loopback redirect on host and path.
export const OMEGA_OAUTH_REDIRECT_URI = "http://127.0.0.1/callback";

export const OMEGA_OAUTH_METADATA_LOADING =
  "# Loading this gateway's OAuth server metadata…";

export const OMEGA_OAUTH_METADATA_NOTE =
  "# Omega CLI OAuth needs this gateway's OAuth server metadata, which could not be loaded. Use the API key or scoped token option, or ask your gateway administrator for the authorize URL, token URL and an OAuth client ID.";

export function omegaOAuthClientIdNote(registrationEndpoint) {
  const where = registrationEndpoint
    ? `register a public client with the redirect URI ${OMEGA_OAUTH_REDIRECT_URI} at ${registrationEndpoint} (OAuth dynamic client registration) or ask your gateway administrator for one`
    : `ask your gateway administrator for one registered with the redirect URI ${OMEGA_OAUTH_REDIRECT_URI}`;
  return `# Omega CLI OAuth needs an OAuth client ID: ${where}, then enter it above to get the command.`;
}

const FALLBACK_INSTALL_ORIGIN = "https://gateway.invalid";

function oauthClientInstallFromTable(clientId, mcpUrl, clientOAuth) {
  let origin = FALLBACK_INSTALL_ORIGIN;
  let slug = "hub";
  let isHub = true;
  try {
    const parsed = new URL(String(mcpUrl));
    const match = parsed.pathname.match(/^\/mcp\/v\/([^/]+)\/?$/);
    if (match) {
      const decoded = decodeURIComponent(match[1]);
      if (SLUG_PATTERN.test(decoded)) {
        slug = decoded;
        isHub = false;
      }
    }
    if (
      ["https:", "http:"].includes(parsed.protocol) &&
      !isPlaceholderGatewayUrl(parsed.origin)
    ) {
      origin = parsed.origin;
    }
  } catch {
    // Keep fallback origin so clientInstalls still provides the authoritative note.
  }

  try {
    const rows = clientInstalls(origin, slug, { clientOAuth });
    const row = rows.find((item) => item.id === clientId);
    if (!row) return null;
    if (row.oauthUnavailable) {
      return `# ${row.name}\n# ${row.note}`;
    }
    const targetUrl =
      origin === FALLBACK_INSTALL_ORIGIN || isHub ? mcpUrl : row.snippet;
    return `# ${row.name}\n# ${row.note}\n${targetUrl}`;
  } catch {
    return null;
  }
}

const SDK_KEY_NOTE =
  "SDK clients connect with a gateway API key; OAuth needs a sign-in flow in your app.";

// JSON has no comments, so the file a JSON snippet goes in is said beside it.
const JSON_SNIPPET_FILES = {
  cursor: "~/.cursor/mcp.json",
  windsurf: "~/.codeium/windsurf/mcp_config.json",
  vscode: ".vscode/mcp.json",
};

/** The file a client's JSON snippet is saved in, or null for other snippets. */
export const snippetFile = (clientId) => JSON_SNIPPET_FILES[clientId] ?? null;

export function buildUniversalClientSnippet({
  clientId,
  mcpUrl,
  authMode = "token",
  oauth = null,
}) {
  const isOAuth = authMode === "oauth";
  // One server name for every client. Access is set by the gateway key (or
  // the virtual server in the URL), not by a scope choice in this dialog.
  const serverName = "future-agi-mcp";

  if (clientId === "claude" || clientId === "chatgpt") {
    const fromTable = oauthClientInstallFromTable(clientId, mcpUrl, isOAuth);
    if (fromTable) return fromTable;
  }

  if (clientId === "claude-code") {
    if (isOAuth) {
      return `# OAuth 2.1 login (when gateway OAuth is enabled)
claude mcp add --transport http ${serverName} "${mcpUrl}"`;
    }
    return `# Scoped Gateway API Key (Authorization: Bearer)
claude mcp add --transport http ${serverName} "${mcpUrl}" \\
  --header "Authorization: Bearer \${${API_KEY_ENV}}"`;
  }

  if (clientId === "cursor") {
    const config = {
      mcpServers: {
        [serverName]: isOAuth
          ? {
              url: mcpUrl,
              transport: "streamable-http",
              auth: { type: "oauth2" },
            }
          : {
              url: mcpUrl,
              transport: "streamable-http",
              headers: {
                Authorization: `Bearer \${env:${API_KEY_ENV}}`,
              },
            },
      },
    };
    return JSON.stringify(config, null, 2);
  }

  if (clientId === "windsurf") {
    const config = {
      mcpServers: {
        [serverName]: isOAuth
          ? {
              serverUrl: mcpUrl,
              transport: "streamable-http",
              oauth: true,
            }
          : {
              serverUrl: mcpUrl,
              transport: "streamable-http",
              headers: {
                Authorization: `Bearer \${env:${API_KEY_ENV}}`,
              },
            },
      },
    };
    return JSON.stringify(config, null, 2);
  }

  if (clientId === "vscode") {
    const config = isOAuth
      ? {
          servers: {
            [serverName]: {
              type: "http",
              url: mcpUrl,
            },
          },
        }
      : {
          inputs: [
            {
              type: "promptString",
              id: "agentccApiKey",
              description: "Future AGI Gateway API key",
              password: true,
            },
          ],
          servers: {
            [serverName]: {
              type: "http",
              url: mcpUrl,
              headers: {
                Authorization: "Bearer ${input:agentccApiKey}",
              },
            },
          },
        };
    return JSON.stringify(config, null, 2);
  }

  if (clientId === "codex") {
    if (isOAuth) {
      return `# ~/.codex/config.toml (authenticate via gateway OAuth)
[mcp_servers.${serverName}]
url = ${JSON.stringify(mcpUrl)}`;
    }
    return `# ~/.codex/config.toml (export ${API_KEY_ENV} in your shell first)
[mcp_servers.${serverName}]
url = ${JSON.stringify(mcpUrl)}
bearer_token_env_var = ${JSON.stringify(API_KEY_ENV)}`;
  }

  if (clientId === "omega-cli") {
    if (isOAuth) {
      // Released Omega CLI versions only sign in to a server that was added
      // with its OAuth endpoints and client ID; `omega mcp login` on a bare
      // `--url` entry refuses with "server has no OAuth configuration".
      const endpoints = omegaOAuthEndpoints(oauth);
      if (!endpoints) {
        return oauth?.loading
          ? OMEGA_OAUTH_METADATA_LOADING
          : OMEGA_OAUTH_METADATA_NOTE;
      }
      const omegaClientId = validOmegaClientId(oauth?.clientId);
      if (!omegaClientId) {
        return omegaOAuthClientIdNote(endpoints.registration);
      }
      return `# Sign in with the gateway's OAuth 2.1 server & mount connected tools
omega mcp add ${serverName} --url "${mcpUrl}" \\
  --oauth-authorize "${endpoints.authorize}" \\
  --oauth-token "${endpoints.token}" \\
  --oauth-client-id "${omegaClientId}" \\
  --oauth-resource "${mcpUrl}"
omega mcp login ${serverName}
omega mcp test ${serverName}`;
    }
    return `# Use a scoped gateway API key with Omega CLI
export ${API_KEY_ENV}="sk-agentcc-..."
omega mcp add ${serverName} --url "${mcpUrl}" --auth-token-env ${API_KEY_ENV}
omega mcp test ${serverName}`;
  }

  // The public MCP SDKs, with a gateway key. Their OAuth needs a sign-in flow
  // of the application's own, which no snippet can supply.
  if (clientId === "sdk-ts") {
    const note = isOAuth ? `// ${SDK_KEY_NOTE}\n` : "";
    return `${note}// npm install @modelcontextprotocol/sdk
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";

const client = new Client({ name: "my-app", version: "1.0.0" });
await client.connect(
  new StreamableHTTPClientTransport(new URL(${JSON.stringify(mcpUrl)}), {
    requestInit: {
      headers: { Authorization: \`Bearer \${process.env.${API_KEY_ENV}}\` },
    },
  }),
);
console.log(await client.listTools());
await client.close();`;
  }

  const note = isOAuth ? `# ${SDK_KEY_NOTE}\n` : "";
  return `${note}# pip install "mcp>=2"
import asyncio
import os

from mcp import Client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

headers = {"Authorization": "Bearer " + os.environ["${API_KEY_ENV}"]}


async def main():
    async with create_mcp_http_client(headers=headers) as http_client:
        transport = streamable_http_client(${JSON.stringify(mcpUrl)}, http_client=http_client)
        async with Client(transport) as client:
            print(await client.list_tools())


asyncio.run(main())`;
}
