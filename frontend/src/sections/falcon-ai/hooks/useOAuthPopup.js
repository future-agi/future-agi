import { useCallback, useEffect, useRef, useState } from "react";
import { safeOAuthAuthorizationUrl } from "src/utils/oauth-redirect";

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
export function useOAuthPopup() {
  const [notice, setNotice] = useState(null);
  const popupRef = useRef(null);
  const timerRef = useRef(null);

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
      const popup = window.open(
        authUrl,
        OAUTH_POPUP_NAME,
        OAUTH_POPUP_FEATURES,
      );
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
      stopWatching();
      setNotice(null);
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
