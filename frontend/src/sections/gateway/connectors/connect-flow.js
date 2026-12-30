// What the Integrations page reads to connect a sign-in (OAuth) app, and the
// one rule for the URLs it follows. The page builds no sign-in URL itself:
// every one comes from the API, and one the page cannot vouch for is
// treated as absent, so its button is not drawn.
//
// The contract (served through the connector catalog API by the per-person
// connect routes under /agentcc/mcp/connect/, the org's own OAuth client
// routes and the organization's one shared sign-in account):
//
// A provider card (catalog `providers[]`) that signs in:
//   credential   { mode: "per_user" | "shared", kind: "oauth", label, help,
//                  help_url }. per_user: each person signs in with their own
//                  account; shared: one account for the organization, signed
//                  in by an Owner or Admin.
//   account_modes  the modes the org may add it in: "user" (per_user) and
//                  "agent" (shared).
//   connect      sent only when this deployment serves the provider's sign-in
//                end to end, as { served: true, own_app? }. Without
//                served === true the provider is not shown at all
//                (catalog-model.js signInServed).
//   connect.own_app  sent when the org may sign in through its own OAuth app
//                (stored through the org's own OAuth client routes, and
//                picked when a connect starts by the client resolver,
//                mcp_connect_clients): { client_group, redirect_uri,
//                required }. redirect_uri is the callback the org registers
//                with the vendor; required is true when only the org's own
//                app can serve this sign-in.
//
// A server record (an app's `servers[]`), for the user reading the page:
//   credential_mode  "per_user" | "shared"
//   connected    whether this user's calls have an account to use
//   connect_url  where this user goes to sign in: their own account
//                (per_user), or the org's one account (shared, Owner or
//                Admin). Absent when this user may not start a sign-in.
//   accounts     [{ id, scope: "user" | "shared", label, mine, status,
//                disconnect_url? }]: the accounts on the server this user may
//                see. disconnect_url is sent where this user may disconnect it.
//
// Adding a sign-in app (POST apps/{app}/add/ {provider, mode,
// url_variables}) sends no credential; its result carries connect_url, where
// the admin goes next to sign in.

import { HOST_API } from "src/config-global";

export const CONNECT_PREFIX = "/agentcc/mcp/connect/";

// The absolute URL to follow for `url` from the API, or null. It must be a
// path on the API ("/agentcc/mcp/connect/...") or an absolute URL on the
// API's own origin, with no user name or password, that still lies under
// the connect routes once resolved.
export function connectTarget(url, apiBase = HOST_API) {
  if (typeof url !== "string" || url === "") return null;
  let api;
  let resolved;
  try {
    api = new URL(apiBase);
    resolved =
      url.startsWith("/") && !url.startsWith("//")
        ? new URL(url, api.origin)
        : new URL(url);
  } catch {
    return null;
  }
  if (resolved.origin !== api.origin) return null;
  if (resolved.username || resolved.password) return null;
  if (!resolved.pathname.startsWith(CONNECT_PREFIX)) return null;
  return resolved.href;
}

// Sends the browser to a sign-in URL connectTarget or authorizeTarget
// returned. The sign-in runs on the API and comes back to the console when
// it is done.
export function openSignIn(url) {
  window.location.assign(url);
}

// The vendor's sign-in page to follow for the authorize_url a connect start
// answered (POST /agentcc/mcp/connect/{server_id}/start/), or null. It must
// be an absolute URL with no user name or password. https always; plain http
// only on a deployment whose own API is plain http (a local one), so a
// console served over https never sends anyone to a sign-in page over plain
// http. The API chose the page through its own egress policy; this adds no
// host of its own.
export function authorizeTarget(url, apiBase = HOST_API) {
  if (typeof url !== "string" || url === "") return null;
  let api;
  let target;
  try {
    api = new URL(apiBase);
    target = new URL(url);
  } catch {
    return null;
  }
  if (target.username || target.password) return null;
  if (target.protocol === "https:") return target.href;
  if (target.protocol === "http:" && api.protocol === "http:") {
    return target.href;
  }
  return null;
}

// Where a sign-in leads, from the address authorizeTarget returned: the host of
// the `page` where the person signs in, and of the `server` that gets the access,
// which the API names there (RFC 8707 "resource"); "" when it names none. Said
// before the person leaves for that page.
export function signInHosts(target) {
  const url = new URL(target);
  let server = "";
  try {
    server = new URL(url.searchParams.get("resource")).hostname;
  } catch {
    // A sign-in may name no server.
  }
  return { page: url.hostname, server };
}

// What to do when the vendor's page is not about the server named before it.
export const LEAVE_WARNING =
  "If the page that opens asks for access to something else, close it.";

// The account modes an org may add a sign-in provider in, each with what it
// means, each person's own account first.
const ACCOUNT_MODE_TEXT = {
  user: "Each person signs in with their own account",
  agent: "One account for the organization, signed in by an Owner or Admin",
};

export function accountModes(provider) {
  const declared = provider?.account_modes || [];
  return ["user", "agent"]
    .filter((mode) => declared.includes(mode))
    .map((mode) => ({ id: mode, label: ACCOUNT_MODE_TEXT[mode] }));
}

// Where this user signs in to an added server's account, or null: the API's
// connect_url, on its own sign-in path, for a provider whose sign-in it
// says it serves. Each person signs in to their own account (per_user); the
// organization's one shared account is an Owner's or Admin's to sign in.
export function serverSignIn(server, provider, canManage, apiBase = HOST_API) {
  if (!server || !provider?.connect || provider.connect.served !== true) {
    return null;
  }
  const target = connectTarget(server.connect_url, apiBase);
  if (!target) return null;
  if (server.credential_mode === "per_user") return target;
  return canManage ? target : null;
}

// Start permission belongs to this server, not just to a URL on the API.
export function serverStartTarget(url, serverId, apiBase = HOST_API) {
  if (!serverId) return null;
  const target = connectTarget(url, apiBase);
  const path = `${CONNECT_PREFIX}${encodeURIComponent(serverId)}/start/`;
  return target && new URL(target).pathname === path ? target : null;
}

export function serverDisconnectTarget(url, serverId, apiBase = HOST_API) {
  if (!serverId) return null;
  const target = connectTarget(url, apiBase);
  const path = `${CONNECT_PREFIX}${encodeURIComponent(serverId)}/`;
  return target && new URL(target).pathname === path ? target : null;
}

export const QUICK_CONNECT_PREFIX = "/agentcc/connectors/apps/";

// Validates a server-sent 1-click quick-connect URL so the browser only ever
// posts with credentials to this API's own quick-connect route for this app.
export function quickConnectTarget(url, appId, apiBase = HOST_API) {
  if (typeof url !== "string" || url === "" || !appId) return null;
  let api;
  let resolved;
  try {
    api = new URL(apiBase);
    resolved =
      url.startsWith("/") && !url.startsWith("//")
        ? new URL(url, api.origin)
        : new URL(url);
  } catch {
    return null;
  }
  if (resolved.origin !== api.origin) return null;
  if (resolved.username || resolved.password) return null;
  const expectedPath = `${QUICK_CONNECT_PREFIX}${encodeURIComponent(appId)}/quick-connect/`;
  const normalized = resolved.pathname.endsWith("/")
    ? resolved.pathname
    : `${resolved.pathname}/`;
  if (normalized !== expectedPath) return null;
  return resolved.href;
}

// Resolves the quick-connect URL for an app: prefers backend-provided
// `app.quick_connect_url`, and falls back to deriving it from the contracted
// `connectorAdd(appId)` endpoint so older payloads work without hardcoding raw paths.
export function deriveQuickConnectUrl(app, connectorAddFn, apiBase = HOST_API) {
  const appId = app?.id;
  if (!appId) return null;
  if (typeof app.quick_connect_url === "string" && app.quick_connect_url) {
    const validated = quickConnectTarget(app.quick_connect_url, appId, apiBase);
    if (validated) return validated;
  }
  if (typeof connectorAddFn === "function") {
    const addPath = connectorAddFn(appId);
    if (typeof addPath === "string" && /\/add\/?$/.test(addPath)) {
      const candidate = addPath.replace(/\/add\/?$/, "/quick-connect/");
      return quickConnectTarget(candidate, appId, apiBase);
    }
  }
  return null;
}

// Validates a managed MCP detail URL so the browser only ever reads this API's
// own `/agentcc/connectors/apps/<app_id>/managed/` route for this app.
export function managedMcpTarget(url, appId, apiBase = HOST_API) {
  if (typeof url !== "string" || url === "" || !appId) return null;
  let api;
  let resolved;
  try {
    api = new URL(apiBase);
    resolved =
      url.startsWith("/") && !url.startsWith("//")
        ? new URL(url, api.origin)
        : new URL(url);
  } catch {
    return null;
  }
  if (resolved.origin !== api.origin) return null;
  if (resolved.username || resolved.password) return null;
  const expectedPath = `${QUICK_CONNECT_PREFIX}${encodeURIComponent(appId)}/managed/`;
  const normalized = resolved.pathname.endsWith("/")
    ? resolved.pathname
    : `${resolved.pathname}/`;
  if (normalized !== expectedPath) return null;
  return resolved.href;
}

// Resolves GET /agentcc/connectors/apps/<app_id>/managed/ from contracted endpoints.
export function deriveManagedMcpUrl(
  appId,
  gatewayEndpoints,
  apiBase = HOST_API,
) {
  if (!appId) return null;
  if (typeof gatewayEndpoints?.connectorManaged === "function") {
    const validated = managedMcpTarget(
      gatewayEndpoints.connectorManaged(appId),
      appId,
      apiBase,
    );
    if (validated) return validated;
  }
  if (typeof gatewayEndpoints?.connectorAdd === "function") {
    const addPath = gatewayEndpoints.connectorAdd(appId);
    if (typeof addPath === "string" && /\/add\/?$/.test(addPath)) {
      const candidate = addPath.replace(/\/add\/?$/, "/managed/");
      return managedMcpTarget(candidate, appId, apiBase);
    }
  }
  return null;
}
