import { useCallback, useEffect, useRef, useState } from "react";
import { HOST_API } from "src/config-global";
import { safeOAuthAuthorizationUrl } from "src/utils/oauth-redirect";

// Parsed url, or null when it cannot be parsed. "null" (an opaque origin) and
// the empty string are unparsable on purpose. With a `base`, a relative or
// empty value resolves to the base (the page itself).
function parseUrl(value, base) {
  try {
    return new URL(value, base);
  } catch {
    return null;
  }
}

// Whether `origin` is the origin the OAuth callback page is served from: the
// API's own origin exactly, or an https origin on the API's host. The second
// form covers a TLS proxy: the backend builds its own address with
// request.build_absolute_uri(), which can come out as http:// while the browser
// lands on https://. The scheme may be upgraded to https but never downgraded:
// an http: origin is accepted only when it is the API's exact origin.
function isApiCallbackOrigin(origin) {
  const api = parseUrl(HOST_API, window.location.href);
  const sender = parseUrl(origin);
  if (!api || !sender) return false;
  if (sender.origin === api.origin) return true;
  return sender.protocol === "https:" && sender.host === api.host;
}

const OAUTH_POPUP_NAME = "falcon_oauth";
const OAUTH_POPUP_FEATURES = "width=600,height=700,popup=yes";
const POPUP_POLL_MS = 500;

// Opens a connector's OAuth authorization page in a popup and keeps the way
// back when that fails. The authorization URL arrives after slow awaits, so
// the browser may refuse the popup (window.open returns null); the user may
// also close an opened popup before the callback arrives. Either leaves a
// `notice` the caller renders, and `continueSignIn` re-opens the SAME url from
// the user's own click. It never asks the backend for a new URL, because every
// authenticate call rotates the OAuth state.
//
// notice: null | { connectorId, authUrl, reason: "blocked" | "closed" }
//
// onCallback({ connectorId, status, message }) runs for every
// falcon_oauth_callback message. connectorId is the connector the most recent
// popup was opened for (null when none is pending), not whatever is selected.
export function useOAuthPopup({ onCallback } = {}) {
  const [notice, setNotice] = useState(null);
  const popupRef = useRef(null);
  const timerRef = useRef(null);
  const pendingConnectorRef = useRef(null);
  // The window this hook opened (including via Continue sign-in). Only a
  // message whose event.source is this window is a real callback; null when the
  // popup was blocked, so nothing can be valid then.
  const openedWindowRef = useRef(null);
  const onCallbackRef = useRef(onCallback);

  useEffect(() => {
    onCallbackRef.current = onCallback;
  }, [onCallback]);

  const stopWatching = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    popupRef.current = null;
  }, []);

  const openPopup = useCallback(
    (connectorId, authUrl) => {
      stopWatching();
      pendingConnectorRef.current = connectorId;
      const popup = window.open(
        authUrl,
        OAUTH_POPUP_NAME,
        OAUTH_POPUP_FEATURES,
      );
      openedWindowRef.current = popup || null;
      if (!popup) {
        setNotice({ connectorId, authUrl, reason: "blocked" });
        return false;
      }
      setNotice(null);
      popupRef.current = popup;
      timerRef.current = window.setInterval(() => {
        if (popupRef.current?.closed) {
          stopWatching();
          setNotice({ connectorId, authUrl, reason: "closed" });
        }
      }, POPUP_POLL_MS);
      return true;
    },
    [stopWatching],
  );

  // Opens the popup for a freshly returned authorization url. Anything that is
  // not an https authorization page is refused (returns false, nothing opens).
  const startSignIn = useCallback(
    (connectorId, authUrl) => {
      const safeUrl = safeOAuthAuthorizationUrl(authUrl);
      if (!safeUrl) return false;
      return openPopup(connectorId, safeUrl.href);
    },
    [openPopup],
  );

  // Call straight from a click handler so the open has a fresh user gesture.
  const continueSignIn = useCallback(() => {
    if (!notice) return;
    openPopup(notice.connectorId, notice.authUrl);
  }, [notice, openPopup]);

  // The callback page posts this when it finishes, success or not.
  useEffect(() => {
    const handler = (event) => {
      if (event.data?.type !== "falcon_oauth_callback") return;
      // Both checks run before anything changes. Any other window that can
      // reach this one could post the same shape and get its text shown, so
      // only our own popup is believed...
      const opened = openedWindowRef.current;
      if (!opened || event.source !== opened) return;
      // ...and only while it shows our callback page. The popup first visits
      // an authorization server the user chose, and that page runs inside this
      // very window, so it passes the source check. The callback page is
      // served by the backend, so require the API's origin (see above).
      if (!isApiCallbackOrigin(event.origin)) return;
      const connectorId = pendingConnectorRef.current;
      pendingConnectorRef.current = null;
      openedWindowRef.current = null;
      stopWatching();
      setNotice(null);
      onCallbackRef.current?.({
        connectorId,
        status: event.data.status,
        message: event.data.message,
      });
    };
    window.addEventListener("message", handler);
    return () => {
      window.removeEventListener("message", handler);
      stopWatching();
    };
  }, [stopWatching]);

  return { notice, startSignIn, continueSignIn };
}

export default useOAuthPopup;
