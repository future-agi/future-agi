// Checks for addresses the app navigates to during OAuth flows. Each returns
// the parsed address to navigate to, or null when the address is refused.
// Navigate to the returned href, not the original string, so the address that
// was checked is the address that is opened.

// Private-use schemes MCP clients register as redirect URIs. Mirrors
// ALLOWED_PRIVATE_USE_REDIRECT_SCHEMES in futureagi/mcp_server/oauth_utils.py.
export const ALLOWED_REDIRECT_APP_PROTOCOLS = new Set([
  "cursor:",
  "vscode:",
  "vscode-insiders:",
  "claude:",
  "windsurf:",
]);

// URL.hostname keeps the brackets around an IPv6 address.
const LOOPBACK_HOSTNAMES = new Set(["localhost", "127.0.0.1", "[::1]"]);

const parse = (value) => {
  if (typeof value !== "string" || !value) return null;
  try {
    return new URL(value);
  } catch {
    return null;
  }
};

const hasUserInfo = (url) => Boolean(url.username || url.password);

// Where the MCP consent page may send the browser after approve or deny:
// https, http on a loopback host, or one of the app schemes above.
export const safeOAuthRedirectUrl = (value) => {
  const url = parse(value);
  if (!url || hasUserInfo(url)) return null;
  const protocol = url.protocol.toLowerCase();
  if (protocol === "https:") return url.hostname ? url : null;
  if (protocol === "http:") {
    return LOOPBACK_HOSTNAMES.has(url.hostname.toLowerCase()) ? url : null;
  }
  return ALLOWED_REDIRECT_APP_PROTOCOLS.has(protocol) ? url : null;
};

// The authorization page of a remote MCP server, opened in a popup: https
// only, matching what the backend accepts from the server's metadata.
export const safeOAuthAuthorizationUrl = (value) => {
  const url = parse(value);
  if (!url || hasUserInfo(url)) return null;
  return url.protocol === "https:" && url.hostname ? url : null;
};
