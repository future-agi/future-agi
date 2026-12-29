import { HOST_API } from "src/config-global";
import { SS_KEY_USER_ID, SS_KEY_WS_UID_SUPPORTED } from "src/utils/sessionKeys";

export const WS_AUTH_UID_CAPABILITY_HEADER = "x-fi-ws-auth-uid";

// Record whether the backend advertised support for the 3rd subprotocol entry
// (`uid.<id>`) on GET /accounts/user-info/. Older backends omit this header, so
// clients send only 2 entries to them. Socket closes never clear this flag.
export function recordWsUidCapability(headers) {
  const raw =
    typeof headers?.get === "function"
      ? headers.get(WS_AUTH_UID_CAPABILITY_HEADER)
      : (headers?.[WS_AUTH_UID_CAPABILITY_HEADER] ??
        headers?.["X-FI-WS-Auth-Uid"]);
  const supported = raw === "1" || raw === "true" || raw === true;
  try {
    if (supported) {
      sessionStorage.setItem(SS_KEY_WS_UID_SUPPORTED, "1");
    } else {
      sessionStorage.removeItem(SS_KEY_WS_UID_SUPPORTED);
    }
  } catch {
    // Ignore storage access errors in restricted browsing contexts.
  }
  return supported;
}

export function isWsUidSupported() {
  try {
    return sessionStorage.getItem(SS_KEY_WS_UID_SUPPORTED) === "1";
  } catch {
    return false;
  }
}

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
export function authProtocols(
  token,
  accountId = tabAccountId(),
  includeAccountId = isWsUidSupported(),
) {
  const protocols = ["fi.auth.v1", `bearer.${encodeOffer(token)}`];
  if (includeAccountId && accountId) {
    protocols.push(`uid.${encodeOffer(String(accountId))}`);
  }
  return protocols;
}

// How often a socket waiting for the tab's account checks for it. Writes to
// sessionStorage in the same tab send no event, so it checks on a timer.
export const ACCOUNT_WAIT_INTERVAL_MS = 100;
export const ACCOUNT_WAIT_TIMEOUT_MS = 15_000;

const CONNECTING = 0;
const CLOSED = 3;
const EVENT_TYPES = ["open", "message", "error", "close"];

/**
 * Stands in for a WebSocket while a signed-in tab does not know its account
 * yet, so that no socket opens without the account entry. Once the account
 * id is stored it opens the real socket and passes its events on. Callers use
 * it like a WebSocket: `on*` handlers, add/removeEventListener, readyState,
 * send and close. Closing it before it opens means it never opens.
 */
class SocketAwaitingAccount {
  constructor(url, token) {
    this.url = url;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.onclose = null;
    this._token = token;
    this._socket = null;
    this._closedBeforeOpen = false;
    this._listeners = Object.fromEntries(
      EVENT_TYPES.map((type) => [type, new Set()]),
    );
    this._timer = setInterval(
      () => this._openOnceAccountKnown(),
      ACCOUNT_WAIT_INTERVAL_MS,
    );
    this._waitTimer = setTimeout(
      () => this._timeoutWait(),
      ACCOUNT_WAIT_TIMEOUT_MS,
    );
  }

  get readyState() {
    if (this._socket) return this._socket.readyState;
    return this._closedBeforeOpen ? CLOSED : CONNECTING;
  }

  get protocol() {
    return this._socket ? this._socket.protocol : "";
  }

  addEventListener(type, listener) {
    this._listeners[type]?.add(listener);
  }

  removeEventListener(type, listener) {
    this._listeners[type]?.delete(listener);
  }

  send(data) {
    if (!this._socket) {
      throw new Error("The socket has not opened yet.");
    }
    this._socket.send(data);
  }

  close(code = 1000, reason = "") {
    if (this._socket) {
      this._socket.close(code, reason);
      return;
    }
    if (this._closedBeforeOpen) return;
    this._closedBeforeOpen = true;
    clearInterval(this._timer);
    clearTimeout(this._waitTimer);
    this._dispatch("close", { code, reason, wasClean: true });
  }

  _timeoutWait() {
    if (this._socket || this._closedBeforeOpen) return;
    this._closedBeforeOpen = true;
    clearInterval(this._timer);
    clearTimeout(this._waitTimer);
    this._dispatch("close", {
      code: 1006,
      reason: "Account wait timed out",
      wasClean: false,
    });
  }

  _openOnceAccountKnown() {
    if (this._closedBeforeOpen || !tabAccountId()) return;
    clearInterval(this._timer);
    clearTimeout(this._waitTimer);
    const socket = new WebSocket(this.url, authProtocols(this._token));
    this._socket = socket;
    EVENT_TYPES.forEach((type) => {
      const forward = (event) => this._dispatch(type, event);
      if (typeof socket.addEventListener === "function") {
        socket.addEventListener(type, forward);
      } else {
        socket[`on${type}`] = forward;
      }
    });
  }

  _dispatch(type, event) {
    this[`on${type}`]?.call(this, event);
    this._listeners[type].forEach((listener) => listener.call(this, event));
  }
}

/**
 * Open a socket that offers `token`. A tab that offers a token is signed in,
 * and its offer must name its account: while the tab does not know its
 * account id yet, the socket waits and opens as soon as the id is stored.
 * Without a token the socket opens at once with no offer, and the server
 * refuses it.
 *
 * @returns {WebSocket} a WebSocket, or a stand-in callers use the same way
 */
export function openSocketWithToken(url, token) {
  if (!token) return new WebSocket(url);
  if (!tabAccountId()) return new SocketAwaitingAccount(url, token);
  return new WebSocket(url, authProtocols(token));
}

/**
 * The server selects the fixed protocol on both acceptance and auth rejection.
 *
 * @returns {WebSocket} a WebSocket, or a stand-in callers use the same way
 */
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

  return openSocketWithToken(url.href, token);
}
