import { HOST_API } from "src/config-global";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

// Subprotocol offers must be HTTP tokens, including for padded credentials.
const encodeOffer = (value) =>
  encodeURIComponent(value).replace(/\(/g, "%28").replace(/\)/g, "%29");

// The account this browser tab shows, or null when it does not know one.
// sessionStorage belongs to the tab, so a sign-in in another tab leaves it
// as it is. A missing id can be stored as the text "undefined" or "null".
const tabAccountId = () => {
  try {
    const id = sessionStorage.getItem(SS_KEY_USER_ID);
    return id && id !== "undefined" && id !== "null" ? id : null;
  } catch {
    return null;
  }
};

// The subprotocol offer that carries the access token: the protocol name, the
// bearer token and, when the tab knows its account, that account's id, in
// this order. The server closes with 4001 when the token belongs to another
// account than the tab shows. Build it only here. Neither the token nor the
// account id goes into the URL.
export function authProtocols(token, accountId = tabAccountId()) {
  const protocols = ["fi.auth.v1", `bearer.${encodeOffer(token)}`];
  if (accountId) protocols.push(`uid.${encodeOffer(String(accountId))}`);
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
