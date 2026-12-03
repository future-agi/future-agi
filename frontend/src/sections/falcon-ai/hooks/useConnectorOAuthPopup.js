import { useCallback, useEffect, useRef } from "react";

import { HOST_API } from "src/config-global";

export const OAUTH_CALLBACK_TYPE = "falcon_oauth_callback";
const POPUP_NAME = "falcon_oauth";
const POPUP_FEATURES = "width=600,height=700,popup=yes";

function originOf(url) {
  try {
    return new URL(url, window.location.origin).origin;
  } catch {
    return null;
  }
}

// The callback page is served by the API, which may live on its own origin.
function callbackOrigins() {
  return [window.location.origin, originOf(HOST_API)].filter(Boolean);
}

/**
 * Opens a connector's OAuth consent popup and reports its result.
 *
 * Only the callback posted by the popup this hook opened, from the API's
 * origin, for the connector that popup was opened for, is accepted. The
 * reported id is the one recorded when the popup was opened, not whichever
 * connector happens to be selected when the callback arrives.
 *
 * @param {Function} onComplete  ({ connectorId, status, message }) => void
 * @returns {Function}           (authUrl, connectorId) => Window | null
 */
export function useConnectorOAuthPopup(onComplete) {
  const pendingRef = useRef(null);
  const onCompleteRef = useRef(onComplete);

  useEffect(() => {
    onCompleteRef.current = onComplete;
  }, [onComplete]);

  useEffect(() => {
    const handler = (event) => {
      const pending = pendingRef.current;
      if (!pending || !pending.popup || event.source !== pending.popup) return;
      if (!callbackOrigins().includes(event.origin)) return;

      const data = event.data;
      if (data?.type !== OAUTH_CALLBACK_TYPE) return;
      if (String(data.connector_id) !== String(pending.connectorId)) return;

      pendingRef.current = null;
      onCompleteRef.current?.({
        connectorId: pending.connectorId,
        status: data.status,
        message: data.message,
      });
    };
    window.addEventListener("message", handler);
    return () => window.removeEventListener("message", handler);
  }, []);

  return useCallback((authUrl, connectorId) => {
    const popup = window.open(authUrl, POPUP_NAME, POPUP_FEATURES);
    pendingRef.current = popup ? { popup, connectorId } : null;
    return popup;
  }, []);
}
