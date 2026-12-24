export function getMCPServerId(server) {
  return server?.server_id || server?.id || server?.name || "";
}

export function getMCPServerToolCount(server) {
  const count = server?.tool_count ?? server?.toolCount ?? server?.tools;
  const known = count != null && Number.isFinite(Number(count));
  return known ? Number(count) : null;
}

function listedToolCount(serverId, tools) {
  const listed = (tools || []).filter(
    (tool) => (tool.server_id || tool.server) === serverId,
  );
  return listed.length || null;
}

export function knownToolCount(server, tools) {
  return (
    getMCPServerToolCount(server) ??
    listedToolCount(getMCPServerId(server), tools)
  );
}

export function totalToolCount(status, tools) {
  const servers = status?.servers || [];
  if (servers.every((server) => getMCPServerToolCount(server) !== null)) {
    return Number(status?.tools || 0);
  }
  const counts = servers.map((server) => knownToolCount(server, tools));
  return counts.includes(null)
    ? null
    : counts.reduce((total, count) => total + count, 0);
}

export function getMCPServerStatusLabel(server) {
  if (!server) return "Unknown";
  if (server.healthy === true) return "Healthy";
  if (server.healthy === false) return "Unhealthy";

  const status = String(server.status || "").trim();
  if (!status) return "Unknown";

  return status
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

export function getMCPServerStatusColor(server) {
  if (!server) return "default";
  if (server.healthy === true) return "success";
  if (server.healthy === false) return "error";

  const status = String(server.status || "").toLowerCase();
  if (["healthy", "connected", "running", "ok"].includes(status)) {
    return "success";
  }
  if (
    ["unhealthy", "error", "failed", "down", "disconnected"].includes(status)
  ) {
    return "error";
  }
  if (status === "configured") return "info";
  return "default";
}

// A server's stored upstream credential is write-only in the console: a page
// may say whether one is set, and must never show or send back its value.
// `auth` is the legacy inline form (token or key); `credential` is the vault
// reference that replaces it (org config `mcp` v2), whose `secret` is
// push-only and never meant to reach the browser.
export function hasStoredCredential(serverConfig) {
  const auth = serverConfig?.auth || {};
  if (auth.token || auth.key) return true;

  const credential = serverConfig?.credential;
  if (!credential || typeof credential !== "object") return false;
  if (credential.secret) return true;
  if (!credential.mode || credential.mode === "none") return false;
  return (credential.state ?? "active") === "active";
}

// A copy of a stored server config with every secret value removed.
export function stripSecrets(serverConfig) {
  const safe = { ...serverConfig };
  if (safe.auth) {
    safe.auth = { ...safe.auth };
    delete safe.auth.token;
    delete safe.auth.key;
  }
  if (safe.credential) {
    safe.credential = { ...safe.credential };
    delete safe.credential.secret;
  }
  return safe;
}

// MCP counts as enabled only when the status API says `enabled: true`. A
// missing, null or non-boolean flag is not enabled.
export function isMCPEnabled(status) {
  return status?.enabled === true;
}

// Django's status `reason` and error `code` when the deployment runs with MCP
// off: the gateway has no MCP routes and answers every MCP read with 404.
export const MCP_OFF_CODE = "gateway_mcp_disabled";

// MCP is turned off for the whole deployment (not an outage, not an org with
// no servers): the status says so with its reason.
export function isMCPTurnedOff(status) {
  return status?.enabled !== true && status?.reason === MCP_OFF_CODE;
}

// A read Django refused because the deployment runs with MCP off.
export function isMCPOffError(error) {
  return error?.code === MCP_OFF_CODE;
}

// The line an MCP list shows when it has no row: that the read failed, that
// there is nothing to list, or that the filters match nothing.
export function emptyListText(isError, items, noun, noneText, noMatchText) {
  if (isError) return `MCP ${noun} could not be loaded from the gateway.`;
  return items.length === 0 ? noneText : noMatchText;
}

// The page's word while the MCP status read failed: the status banner says
// it, and a server's health chip says it too.
export const MCP_STATUS_UNKNOWN = "Status unknown";

// A server's health as a gateway status chip tone and label: the status
// API's verdict, or "Disabled" for a server the org config turns off. While
// the status could not be read (statusRead false), a server's health is
// unknown, not "Not connected".
export function serverHealth(health, serverConfig, { statusRead = true } = {}) {
  if (serverConfig?.enabled === false) {
    return { tone: "neutral", label: "Disabled" };
  }
  if (!statusRead) return { tone: "neutral", label: MCP_STATUS_UNKNOWN };
  if (!health) return { tone: "neutral", label: "Not connected" };
  const tones = {
    success: "healthy",
    error: "error",
    info: "pending",
    default: "neutral",
  };
  // The gateway keeps serving with the settings that worked until the changed
  // ones connect.
  const label =
    health.healthy === true && health.last_error
      ? "Healthy, the new settings do not connect"
      : getMCPServerStatusLabel(health);
  return { tone: tones[getMCPServerStatusColor(health)] || "neutral", label };
}

// The host of a server URL, for a compact card; the URL itself when it
// does not parse.
export function urlHost(url) {
  if (!url) return "";
  try {
    const parsed = new URL(url);
    return `${parsed.host}${parsed.pathname === "/" ? "" : parsed.pathname}`;
  } catch {
    return String(url);
  }
}

/** "1 prompt", "2 prompts", "0 tools": a count and its word. */
export function plural(value, word) {
  const count = Number(value || 0);
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}
