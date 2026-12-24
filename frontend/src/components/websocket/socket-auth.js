import { enqueueSnackbar } from "notistack";
import {
  getAccessToken,
  getRememberMe,
  hasRefreshCredential,
} from "src/auth/context/jwt/utils";
import axiosInstance, { endpoints } from "src/utils/axios";
import { isTransientRefreshError } from "src/auth/context/jwt/refresh-error";

// The server accepts the handshake and then closes with this code when it
// rejects the token, so "open" alone does not mean the socket is usable.
export const AUTH_REJECTED_CLOSE_CODE = 4003;

// The token is valid but belongs to another account than this tab shows
// (another account signed in from a different tab). The server sends 4001
// with this reason; refreshing would not help, so nothing reconnects.
export const ACCOUNT_SWITCHED_CLOSE_CODE = 4001;
export const ACCOUNT_SWITCHED_CLOSE_REASON = "account_switched";
export const ACCOUNT_SWITCHED_MESSAGE =
  "Another account signed in from a different tab. Reload this page to continue.";

export const isAccountSwitchedClose = (event) =>
  event?.code === ACCOUNT_SWITCHED_CLOSE_CODE &&
  event?.reason === ACCOUNT_SWITCHED_CLOSE_REASON;

/**
 * Show the reload message when the server closes a socket because another tab
 * signed in as a different account (4001 "account_switched"). Other 4001
 * closes carry no such reason and stay silent here. A stable snackbar key
 * prevents duplicate toasts when multiple sockets close together.
 */
export const notifyAccountSwitchedClose = (event) => {
  if (!isAccountSwitchedClose(event)) return false;
  enqueueSnackbar(ACCOUNT_SWITCHED_MESSAGE, {
    variant: "error",
    key: ACCOUNT_SWITCHED_CLOSE_REASON,
    preventDuplicate: true,
  });
  return true;
};

// Stop after this many consecutive token rejections; a new token or a page
// reload starts over.
export const MAX_AUTH_FAILURES = 3;

// The REST client refreshes the access token in storage without updating the
// auth context, so the stored token is the current one. Every tab shares that
// storage, so after a sign-in in another tab it can hold another account's
// token: each offer also names the account this tab shows (authProtocols),
// and the server closes with ACCOUNT_SWITCHED_CLOSE_CODE for such a token.
export const getCurrentAccessToken = (fallback) => getAccessToken() || fallback;

/**
 * After the server rejects a socket token, make sure the next attempt can
 * carry a current one: reuse a token the REST client already refreshed,
 * otherwise let one authenticated request run the REST client's refresh.
 *
 * Retry only when storage or the current session supplies a different token.
 * A successful REST request need not rotate the access token.
 */
export const refreshRejectedSocketToken = async (
  rejectedToken,
  fallback,
  isCurrent,
  timerRef,
) => {
  let delay = 1000;
  while (isCurrent()) {
    if (getCurrentAccessToken(fallback) !== rejectedToken) return true;
    if (!getRememberMe() || !hasRefreshCredential()) return false;
    try {
      await axiosInstance.get(endpoints.auth.me);
    } catch (error) {
      if (!isCurrent()) return false;
      if (getCurrentAccessToken(fallback) !== rejectedToken) return true;
      if (isTransientRefreshError(error)) {
        // Retry the refresh, not the socket with its already rejected token.
        // The owning connection clears this timer on teardown.
        await new Promise((resolve) => {
          timerRef.current = setTimeout(() => {
            timerRef.current = null;
            resolve();
          }, delay);
        });
        delay = Math.min(2 * delay, 30000);
        continue;
      }
    }
    return getCurrentAccessToken(fallback) !== rejectedToken;
  }
  return false;
};
