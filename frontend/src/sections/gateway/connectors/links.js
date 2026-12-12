import { paths } from "src/routes/paths";

// The MCP page's Servers tab, and its add flow for a server the catalog does
// not list (the page opens its add dialog on ?add=1).
export const MCP_SERVERS_HREF = `${paths.dashboard.gateway.mcp}?tab=servers`;
export const CUSTOM_SERVER_HREF = `${MCP_SERVERS_HREF}&add=1`;

// A request for an app the catalog does not list goes to support by email:
// the gateway has no feedback form for it. The search the person typed rides
// along as the app they were looking for.
export const REQUEST_APP_EMAIL = "support@futureagi.com";
export function requestAppHref(search) {
  const query = new URLSearchParams({
    subject: "Request an app for the Future AGI gateway",
    body: `The app I looked for: ${(search || "").trim()}`,
  });
  return `mailto:${REQUEST_APP_EMAIL}?${query.toString().replace(/\+/g, "%20")}`;
}

const PUBLIC_FILTERS = [
  ["search", "q"],
  ["category", "category"],
  ["auth", "auth"],
  ["availability", "availability"],
  ["view", "view"],
];

export function readConnectorFilters(params) {
  const view = params.get("view");
  const availability = params.get("availability");
  return {
    search: params.get("q") || "",
    category: params.get("category") || null,
    auth: params.get("auth") || null,
    availability: ["available", "held"].includes(availability)
      ? availability
      : null,
    view: ["connected", "needs-sign-in"].includes(view) ? view : "all",
  };
}

export function writeConnectorFilters(params, filters) {
  for (const [name, key] of PUBLIC_FILTERS) {
    params.delete(key);
    if (filters?.[name] && !(name === "view" && filters.view === "all"))
      params.set(key, filters[name]);
  }
  return params;
}

export function connectorHref(appId, filters) {
  const params = new URLSearchParams();
  if (appId != null) params.set("app", appId);
  writeConnectorFilters(params, filters);
  const query = params.toString();
  return `${paths.dashboard.gateway.integrations}${query ? `?${query}` : ""}`;
}

// The URL carries the routing ID and public filters, not a display name.
export function runnerHref(app, toolName, filters) {
  const query = new URLSearchParams({
    tab: "playground",
    tool: toolName,
    from: app.id,
  });
  writeConnectorFilters(query, filters);
  return `${paths.dashboard.gateway.mcp}?${query.toString()}`;
}

// The name belongs to this actual drawer-to-runner transition. Bind it to
// the existing one-use runner ID, org, gateway and app, never a URL label.
let connectorReturn;
export function rememberConnectorReturn(carryId, orgId, gatewayId, app) {
  connectorReturn = orgId
    ? { carryId, orgId, gatewayId, id: app.id, name: app.name }
    : null;
}

export function readConnectorReturn(carryId, orgId, gatewayId, appId) {
  const saved = connectorReturn;
  if (saved?.carryId !== carryId || !saved) return null;
  return saved.orgId === orgId &&
    saved.gatewayId === gatewayId &&
    saved.id === appId
    ? saved
    : null;
}
