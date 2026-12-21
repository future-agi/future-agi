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

// Every attempt gets a window of its own, so the window a callback comes from
// tells which attempt it belongs to: a reused window would carry an earlier
// attempt's late callback into a newer one. The names are numbered module-wide,
// so two pages using this hook never share one, and carry a per-load token, so
// a popup left open across a reload is not reused either.
const POPUP_LOAD_TOKEN = Date.now().toString(36);
let popupCount = 0;

// The callback page reports a failed token exchange as this prefix plus the
// reason, and the backend stores the bare reason as the connector's last_error.
const TOKEN_EXCHANGE_FAILED = "Token exchange failed: ";

// Whether a sign-in error from the callback page only repeats the connector's
// stored last_error, so a page that shows last_error should not list it again.
// The page cuts its message shorter than the stored error, so a long reason
// arrives as the start of last_error rather than all of it.
export function repeatsStoredError(message, lastError) {
  if (!message || !lastError) return false;
  const reason = message.startsWith(TOKEN_EXCHANGE_FAILED)
    ? message.slice(TOKEN_EXCHANGE_FAILED.length)
    : message;
  return lastError.startsWith(reason);
}

// Opens a connector's OAuth authorization page in a popup and keeps the way
// back when that fails. The authorization URL arrives after slow awaits, so
// the browser may refuse the popup (window.open returns null). That leaves a
// "blocked" notice, and `continueSignIn` opens the SAME url from the user's own
// click: that url never opened, so its OAuth state is unused, while asking the
// backend again would rotate the state and lose the click.
//
// A popup that reads as closed without a callback did not necessarily stop
// early. The callback page posts only through window.opener, and a
// Cross-Origin-Opener-Policy (on the callback page or the authorization
// server's page) cuts that link and makes the popup read as closed here, even
// while sign-in goes on in it. So `isSignedIn(connectorId)` is asked first:
// when it resolves true, onCallback gets a success for that connector.
// Otherwise, or when it fails, a "closed" notice says sign-in did not report
// back. Its url may have been used by then, so that notice carries none: the
// caller offers a fresh sign-in (a new authenticate call) instead.
//
// notice: null
//   | { connectorId, authUrl, reason: "blocked" }
//   | { connectorId, reason: "closed" }
//
// onCallback({ connectorId, status, message }) runs at most once per attempt:
// for the callback its own popup posts, or for a success found after the popup
// read as closed. connectorId is the connector that attempt was opened for, not
// whatever is selected. message is the callback page's text, which can carry
// the connector's sign-in server's own words. It is passed only while the
// attempt is pending; once the user has been told sign-in did not report back,
// a late callback still settles the attempt but its message is undefined.
export function useOAuthPopup({ onCallback, isSignedIn } = {}) {
  const [notice, setNotice] = useState(null);
  const popupRef = useRef(null);
  const timerRef = useRef(null);
  // The attempt this hook started and has not settled, or null:
  //   { connectorId, popup, passesText, alreadyConnected }
  // `popup` is the window it opened (including via Continue sign-in). Only a
  // message whose event.source is that window is the attempt's callback. A
  // blocked attempt opened no window and leaves null, so nothing is believed
  // then. `passesText` is true while the attempt is pending and turns false
  // when the popup read as closed and the user was told sign-in did not report
  // back. `alreadyConnected` is true when the connector was already verified
  // before this sign-in started: closing the popup without a callback must
  // report "closed" rather than mistaking the pre-existing connection for a
  // newly completed sign-in. Settling the attempt, a newer attempt, explicit
  // cancellation and unmount set this to null.
  const pendingRef = useRef(null);
  // Preserves `alreadyConnected` across a blocked open -> continueSignIn retry
  // without altering the public `notice` shape.
  const blockedOptionsRef = useRef(null);
  // Moves on every new attempt, every settled one, cancellation and unmount,
  // so an isSignedIn answer that arrives after any of those is dropped.
  const attemptRef = useRef(0);
  const onCallbackRef = useRef(onCallback);
  const isSignedInRef = useRef(isSignedIn);

  useEffect(() => {
    onCallbackRef.current = onCallback;
    isSignedInRef.current = isSignedIn;
  }, [onCallback, isSignedIn]);

  const stopWatching = useCallback(() => {
    if (timerRef.current !== null) {
      window.clearInterval(timerRef.current);
      timerRef.current = null;
    }
    popupRef.current = null;
  }, []);

  // Ends the pending attempt without reporting a callback. Callers invoke this
  // immediately on a new sign-in click (before awaiting the backend auth URL)
  // so an older pending attempt cannot deliver a late callback in the interim.
  const cancelPendingSignIn = useCallback(() => {
    stopWatching();
    attemptRef.current += 1;
    const previous = pendingRef.current?.popup;
    if (previous && !previous.closed) previous.close?.();
    pendingRef.current = null;
    blockedOptionsRef.current = null;
    setNotice(null);
  }, [stopWatching]);

  // Ends the pending attempt and reports it. Nothing from its popup is
  // believed after this, so one attempt is reported at most once.
  const settle = useCallback(
    (connectorId, status, message) => {
      pendingRef.current = null;
      blockedOptionsRef.current = null;
      attemptRef.current += 1;
      stopWatching();
      setNotice(null);
      onCallbackRef.current?.({ connectorId, status, message });
    },
    [stopWatching],
  );

  const handleClosed = useCallback(
    async (connectorId) => {
      stopWatching();
      const attempt = attemptRef.current;
      const wasAlreadyConnected = Boolean(pendingRef.current?.alreadyConnected);
      let signedIn = false;
      if (!wasAlreadyConnected) {
        try {
          signedIn = Boolean(await isSignedInRef.current?.(connectorId));
        } catch {
          signedIn = false;
        }
      }
      // A newer attempt, the popup's own callback, cancellation or unmount came first.
      if (attempt !== attemptRef.current) return;
      if (signedIn) {
        settle(connectorId, "success");
        return;
      }
      // The user is told sign-in did not report back, so nothing is pending
      // on screen any more. A late callback from the popup still settles this
      // attempt, but its text is not passed on.
      if (pendingRef.current) {
        pendingRef.current = { ...pendingRef.current, passesText: false };
      }
      setNotice({ connectorId, reason: "closed" });
    },
    [stopWatching, settle],
  );

  const openPopup = useCallback(
    (connectorId, authUrl, options = {}) => {
      const alreadyConnected = Boolean(options?.alreadyConnected);
      stopWatching();
      attemptRef.current += 1;
      // One sign-in window at a time, as when every attempt reused one window.
      const previous = pendingRef.current?.popup;
      if (previous && !previous.closed) previous.close?.();
      pendingRef.current = null;
      popupCount += 1;
      const popup = window.open(
        authUrl,
        `${OAUTH_POPUP_NAME}_${POPUP_LOAD_TOKEN}_${popupCount}`,
        OAUTH_POPUP_FEATURES,
      );
      if (!popup) {
        blockedOptionsRef.current = { connectorId, alreadyConnected };
        setNotice({ connectorId, authUrl, reason: "blocked" });
        return false;
      }
      blockedOptionsRef.current = null;
      pendingRef.current = {
        connectorId,
        popup,
        passesText: true,
        alreadyConnected,
      };
      setNotice(null);
      popupRef.current = popup;
      timerRef.current = window.setInterval(() => {
        if (popupRef.current?.closed) handleClosed(connectorId);
      }, POPUP_POLL_MS);
      return true;
    },
    [stopWatching, handleClosed],
  );

  // Opens the popup for a freshly returned authorization url. Anything that is
  // not an https authorization page is refused (returns false, nothing opens).
  const startSignIn = useCallback(
    (connectorId, authUrl, options) => {
      const safeUrl = safeOAuthAuthorizationUrl(authUrl);
      if (!safeUrl) return false;
      return openPopup(connectorId, safeUrl.href, options);
    },
    [openPopup],
  );

  // Call straight from a click handler so the open has a fresh user gesture.
  // Only a blocked attempt is continued: its url never opened.
  const continueSignIn = useCallback(() => {
    if (notice?.reason !== "blocked" || !notice.authUrl) return;
    const alreadyConnected =
      blockedOptionsRef.current?.connectorId === notice.connectorId
        ? blockedOptionsRef.current.alreadyConnected
        : false;
    openPopup(notice.connectorId, notice.authUrl, { alreadyConnected });
  }, [notice, openPopup]);

  // The callback page posts this when it finishes, success or not.
  useEffect(() => {
    const handler = (event) => {
      if (event.data?.type !== "falcon_oauth_callback") return;
      // Both checks run before anything changes. Any other window that can
      // reach this one could post the same shape and get its text shown, so
      // only the popup of the attempt this hook has not settled is believed...
      const pending = pendingRef.current;
      if (!pending?.popup || event.source !== pending.popup) return;
      // ...and only while it shows our callback page. The popup first visits
      // an authorization server the user chose, and that page runs inside this
      // very window, so it passes the source check. The callback page is
      // served by the backend, so require the API's origin (see above).
      if (!isApiCallbackOrigin(event.origin)) return;
      settle(
        pending.connectorId,
        event.data.status,
        pending.passesText ? event.data.message : undefined,
      );
    };
    window.addEventListener("message", handler);
    return () => {
      window.removeEventListener("message", handler);
      stopWatching();
      pendingRef.current = null;
      blockedOptionsRef.current = null;
      attemptRef.current += 1;
    };
  }, [stopWatching, settle]);

  return { notice, startSignIn, continueSignIn, cancelPendingSignIn };
}

export default useOAuthPopup;
