import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useOrganization } from "src/contexts/OrganizationContext";

import { mcpEndpoint } from "../../mcp/virtual/virtualServers";
import {
  authType,
  catalogTools,
  currentProvider,
  isManagedVendorCredential,
  isSignInCredential,
} from "../catalog-model";
import { deriveManagedMcpUrl } from "../connect-flow";
import { CONNECTION_SCOPES, resolveConnectionScope } from "../connection-scope";

export const MANAGED_MCP_QUERY_KEY = ["gateway-connector-managed-mcp"];

function normalizeToolAccess(rawAccess) {
  const value = String(rawAccess || "").toLowerCase();
  if (value === "deny" || value === "blocked" || value === "denied") {
    return "deny";
  }
  if (
    value === "ask" ||
    value === "approval_required" ||
    value === "approve" ||
    value === "confirm"
  ) {
    return "ask";
  }
  return "allow";
}

function normalizeToolsList(tools) {
  if (!Array.isArray(tools)) return [];
  return tools
    .filter((item) => item && typeof item === "object" && item.name)
    .map((item) => ({
      name: String(item.name),
      title:
        typeof item.title === "string" && item.title.trim()
          ? item.title.trim()
          : String(item.name),
      description:
        typeof item.description === "string" ? item.description.trim() : "",
      access: normalizeToolAccess(item.access ?? item.gateway_posture),
    }));
}

export function derivePostureFromCatalog(app, server, provider) {
  const cred = provider?.credential;
  if (isManagedVendorCredential(cred) || app?.one_click_mode === "instant") {
    return "platform_key";
  }
  const kind = authType(cred);
  if (
    kind === "none" ||
    server?.credential_mode === "none" ||
    app?.one_click_mode === "no_auth"
  ) {
    return "no_auth";
  }
  if (kind === "api_key") {
    return "api_key";
  }
  if (isSignInCredential(cred)) {
    if (
      provider?.connect?.registration === "dcr" ||
      app?.one_click_mode === "oauth_dcr"
    ) {
      return "dcr";
    }
    if (provider?.connect?.own_app?.required === true) {
      return "org_oauth";
    }
    if (
      app?.one_click_mode === "oauth_platform" ||
      app?.supports_platform_oauth === true ||
      provider?.connect?.one_click_ready === true
    ) {
      return "platform_oauth";
    }
    return "org_oauth";
  }
  return "api_key";
}

export function buildManagedFallbackFromCatalog({
  app,
  ownRows = [],
  baseUrl = "",
  clientOAuthEnabled = true,
}) {
  if (!app || !Array.isArray(app.servers) || app.servers.length === 0) {
    return null;
  }
  const server = app.servers[0];
  const provider =
    (app.providers || []).find((card) => card.id === server.provider) ||
    currentProvider(app);
  const serverId = server.server_id || app.id;
  const slug = server.virtual_server?.slug || serverId;
  const ownRow = Array.isArray(ownRows)
    ? ownRows.find((row) => row.server_id === serverId)
    : null;
  const scope = resolveConnectionScope(app);
  const posture = derivePostureFromCatalog(app, server, provider);

  let state = "connected";
  if (server.enabled === false) {
    state = "disabled";
  } else if (server.gateway_synced === false) {
    state = "not_synced";
  } else if (
    isSignInCredential(provider?.credential) &&
    !server.connected &&
    ownRow?.status !== "active" &&
    ownRow?.connected !== true
  ) {
    state = "needs_sign_in";
  }

  const rawTools =
    Array.isArray(server.tools) && server.tools.length > 0
      ? server.tools
      : Array.isArray(provider?.tools) && provider.tools.length > 0
        ? provider.tools
        : catalogTools(app);

  const scopes = Array.isArray(server.scopes)
    ? server.scopes
    : Array.isArray(provider?.connect?.scopes)
      ? provider.connect.scopes
      : Array.isArray(provider?.credential?.scopes)
        ? provider.credential.scopes
        : [];

  return {
    app: {
      id: app.id,
      name: app.name || app.id,
      vendor:
        typeof app.vendor === "string"
          ? app.vendor
          : app.vendor?.name || "",
      icon_url: app.icon?.light || app.icon?.dark || app.icon_url || "",
      description: app.description || app.summary || "",
    },
    posture,
    server_id: serverId,
    provider_id: server.provider || provider?.id || "",
    endpoint: {
      url: baseUrl ? mcpEndpoint(baseUrl, slug) : "",
      slug,
      virtual_server_id: server.virtual_server?.id || null,
      client_oauth_enabled: clientOAuthEnabled !== false,
    },
    connection: {
      state,
      scope:
        scope === CONNECTION_SCOPES.PERSONAL ? "personal" : "workspace",
      account_label:
        ownRow?.account_label ||
        server.accounts?.[0]?.label ||
        null,
      connected_at:
        ownRow?.connected_at || server.connected_at || null,
      can_reconnect: isSignInCredential(provider?.credential),
      can_disconnect: true,
    },
    requested_scopes: scopes,
    tools: normalizeToolsList(rawTools),
    gateway_synced: server.gateway_synced !== false,
    _fallback: true,
  };
}

function normalizeManagedPayload(raw, fallbackAppId) {
  const result =
    raw?.result && typeof raw.result === "object" ? raw.result : raw;
  if (!result || typeof result !== "object") return null;

  const appObj = result.app && typeof result.app === "object" ? result.app : {};
  const endpointObj =
    result.endpoint && typeof result.endpoint === "object"
      ? result.endpoint
      : {};
  const connectionObj =
    result.connection && typeof result.connection === "object"
      ? result.connection
      : {};

  const appId = appObj.id || fallbackAppId;
  const serverId = result.server_id || appId;
  const slug = endpointObj.slug || serverId || appId;

  return {
    app: {
      id: appId,
      name: appObj.name || appId,
      vendor:
        typeof appObj.vendor === "string"
          ? appObj.vendor
          : appObj.vendor?.name || "",
      icon_url: appObj.icon_url || appObj.icon?.light || "",
      description: appObj.description || "",
    },
    posture: result.posture || "platform_oauth",
    server_id: serverId,
    provider_id: result.provider_id || "",
    endpoint: {
      url: typeof endpointObj.url === "string" ? endpointObj.url : "",
      slug,
      virtual_server_id: endpointObj.virtual_server_id || null,
      client_oauth_enabled: endpointObj.client_oauth_enabled !== false,
    },
    connection: {
      state: connectionObj.state || "connected",
      scope:
        connectionObj.scope === "personal" || connectionObj.scope === "user"
          ? "personal"
          : "workspace",
      account_label: connectionObj.account_label || null,
      connected_at: connectionObj.connected_at || null,
      can_reconnect: Boolean(connectionObj.can_reconnect),
      can_disconnect: connectionObj.can_disconnect !== false,
    },
    requested_scopes: Array.isArray(result.requested_scopes)
      ? result.requested_scopes.filter((s) => typeof s === "string" && s.trim())
      : [],
    tools: normalizeToolsList(result.tools),
    gateway_synced: result.gateway_synced !== false,
  };
}

export function useManagedMcp(
  appId,
  {
    gatewayId,
    catalogApp = null,
    ownRows = [],
    baseUrl = "",
    clientOAuthEnabled = true,
    enabled = true,
  } = {},
) {
  const { currentOrganizationId: orgId } = useOrganization();
  const { user } = useSafeAuthContext();
  const viewerId = user?.id;
  const url = useMemo(
    () => deriveManagedMcpUrl(appId, endpoints.gateway),
    [appId],
  );

  const query = useQuery({
    queryKey: [
      ...MANAGED_MCP_QUERY_KEY,
      appId,
      gatewayId,
      orgId,
      viewerId,
    ],
    enabled: Boolean(enabled && appId && url),
    staleTime: 15_000,
    retry: false,
    queryFn: async () => {
      try {
        const { data } = await axios.get(url, { withCredentials: true });
        if (data?.status === false && data?.code === "not_connected") {
          return { notConnected: true, code: "not_connected", data: null };
        }
        const normalized = normalizeManagedPayload(data, appId);
        if (!normalized) {
          return { notConnected: true, code: "not_connected", data: null };
        }
        return { notConnected: false, code: null, data: normalized };
      } catch (err) {
        const httpStatus = err?.statusCode ?? err?.response?.status;
        const code = err?.code ?? err?.response?.data?.code;
        if (code === "not_connected") {
          return { notConnected: true, code: "not_connected", data: null };
        }
        if (httpStatus === 404 || httpStatus === 405) {
          return {
            notConnected: true,
            code: httpStatus === 404 ? "route_or_not_connected" : "unsupported",
            data: null,
          };
        }
        throw err;
      }
    },
  });

  const fallback = useMemo(() => {
    // Only synthesize from catalog when the dedicated endpoint is absent or
    // returned a generic 404 without an explicit `not_connected` code.
    if (query.data?.data) return null;
    if (query.data?.code === "not_connected") return null;
    if (!url || query.data?.code === "route_or_not_connected" || query.data?.code === "unsupported") {
      return buildManagedFallbackFromCatalog({
        app: catalogApp,
        ownRows,
        baseUrl,
        clientOAuthEnabled,
      });
    }
    return null;
  }, [
    baseUrl,
    catalogApp,
    clientOAuthEnabled,
    ownRows,
    query.data,
    url,
  ]);

  const resolvedData = query.data?.data || fallback || null;
  const notConnected = Boolean(
    !resolvedData &&
      !query.isLoading &&
      !query.isError &&
      (query.data?.notConnected || !url),
  );

  return {
    ...query,
    managed: resolvedData,
    notConnected,
  };
}
