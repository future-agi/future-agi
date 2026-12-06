import { HOST_API } from "src/config-global";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

// Subprotocol offers must be HTTP tokens, including for padded credentials.
const encodeOffer = (value) =>
  encodeURIComponent(value).replace(/\(/g, "%28").replace(/\)/g, "%29");

// The account this tab shows. Storage shares one access token across tabs;
// the server closes with 4001 when the token belongs to another account.
const tabUserId = () => {
  try {
    const userId = sessionStorage.getItem(SS_KEY_USER_ID);
    return userId && userId !== "undefined" && userId !== "null"
      ? userId
      : null;
  } catch {
    return null;
  }
};

// The subprotocol offer that carries the access token and, when known, the
// tab's user id. The server expects exactly these offers, in this order;
// build it only here. Neither value goes into the URL.
export function authProtocols(token) {
  const protocols = ["fi.auth.v1", `bearer.${encodeOffer(token)}`];
  const userId = tabUserId();
  if (userId) protocols.push(`uid.${encodeOffer(userId)}`);
  return protocols;
}

// The server selects the fixed protocol on both acceptance and auth rejection.
export function openAuthenticatedSocket(path, token, query = {}) {
  const scheme = HOST_API.startsWith("https://") ? "wss" : "ws";
  const host = HOST_API.replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const url = new URL(`${scheme}://${host}${path}`);
  // Keep accepting the legacy workspace ID argument while allowing callers to
  // provide multiple query parameters (for example organization_id).
  const params = typeof query === "string" ? { workspace_id: query } : query;
  Object.entries(params || {}).forEach(([key, value]) => {
    if (value) url.searchParams.set(key, value);
  });

  return new WebSocket(url.href, authProtocols(token));
}
