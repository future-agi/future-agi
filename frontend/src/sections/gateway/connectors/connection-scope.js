/**
 * Personal vs. Workspace connection scope helpers for Connectors & MCP.
 *
 * Personal connections ("Just for me") are isolated to the connecting user's
 * personal agents, chats, and personal MCP sessions.
 * Workspace connections ("Shared across workspace") are shared across all
 * authorized workspace members and team agents.
 */

export const CONNECTION_SCOPES = {
  PERSONAL: "personal",
  WORKSPACE: "workspace",
};

export const PERSONAL_DEFAULT_APPS = new Set([
  "slack",
  "figma",
  "notion",
  "gmail",
  "google-calendar",
  "google-drive",
  "microsoft-outlook",
  "outlook",
  "onedrive",
  "microsoft-onedrive",
  "x",
  "twitter",
  "linkedin",
  "linear",
  "github",
  "higgsfield",
]);

export const WORKSPACE_DEFAULT_APPS = new Set([
  "hubspot",
  "salesforce",
  "zendesk",
  "intercom",
  "pagerduty",
  "stripe",
  "datadog",
  "aws",
  "aws-s3",
  "aws-lambda",
  "jira",
]);

export const CONNECTION_SCOPE_OPTIONS = [
  {
    id: CONNECTION_SCOPES.PERSONAL,
    title: "Just for me (Personal)",
    shortLabel: "Personal",
    badgeLabel: "Personal · Only you",
    description:
      "Only your personal agents, chats, and personal MCP sessions can access this account. Teammates cannot see or invoke it.",
  },
  {
    id: CONNECTION_SCOPES.WORKSPACE,
    title: "Shared across workspace",
    shortLabel: "Workspace",
    badgeLabel: "Workspace · Shared",
    description:
      "Shared across all authorized workspace members and team agents.",
  },
];

export function defaultConnectionScope(appId) {
  const key = String(appId || "")
    .trim()
    .toLowerCase();
  if (PERSONAL_DEFAULT_APPS.has(key)) return CONNECTION_SCOPES.PERSONAL;
  if (WORKSPACE_DEFAULT_APPS.has(key)) return CONNECTION_SCOPES.WORKSPACE;
  return CONNECTION_SCOPES.WORKSPACE;
}

export function normalizeConnectionScope(scope) {
  const value = String(scope || "")
    .trim()
    .toLowerCase();
  if (value === "personal" || value === "user" || value === "per_user") {
    return CONNECTION_SCOPES.PERSONAL;
  }
  if (value === "workspace" || value === "shared" || value === "agent" || value === "org") {
    return CONNECTION_SCOPES.WORKSPACE;
  }
  return null;
}

export function resolveConnectionScope(app) {
  if (!app) return CONNECTION_SCOPES.WORKSPACE;
  const direct = normalizeConnectionScope(app.connection_scope);
  if (direct) return direct;
  const server = Array.isArray(app.servers) ? app.servers[0] : null;
  const fromServer =
    normalizeConnectionScope(server?.connection_scope) ||
    normalizeConnectionScope(server?.credential_mode);
  if (fromServer) return fromServer;
  return defaultConnectionScope(app.id);
}

export function resolveOwnerLabel(app) {
  if (!app) return "Workspace";
  const server = Array.isArray(app.servers) ? app.servers[0] : null;
  const explicit = app.owner_label || server?.owner_label;
  if (typeof explicit === "string" && explicit.trim()) return explicit.trim();
  return resolveConnectionScope(app) === CONNECTION_SCOPES.PERSONAL
    ? "Only you"
    : "Shared";
}

export function isAppConnected(app, readinessByApp) {
  if (!app) return false;
  if (readinessByApp instanceof Map) {
    const entry = readinessByApp.get(app.id);
    if (entry?.status === "connected") return true;
  }
  if (app.connected === true) return true;
  return Array.isArray(app.servers) && app.servers.some((s) => s?.connected);
}
