import React, { useRef } from "react";

import { defaultMessage, isReauthNeeded, OMEGA_STATE } from "../omegaStates";
import ReauthButtons from "./ReauthButtons";
import { useOmegaReauth } from "./reauthContext";

/**
 * For an alert beside a form whose request was turned back because Omega wants
 * a confirmation: `{ text, action }`, or null for any other error.
 *
 * `text` is null where the alert has something more important to say, that an
 * earlier send of the request may have worked. `action` is the button to
 * confirm with, null once it is not needed. Nothing is sent again by itself, so
 * `again` says what to press then ("Press Deploy to send it.").
 */
export function useReauthNote(error, again) {
  const { needed, confirmed, action, secondaryAction } = useOmegaReauth();
  // How often the person had confirmed when this error came up.
  const since = useRef({ error: null, confirmed });
  if (since.current.error !== error) since.current = { error, confirmed };

  const refused = isReauthNeeded(error);
  if (!refused && !error?.reauthNeeded) return null;

  const why = defaultMessage(OMEGA_STATE.REAUTH);
  let text = null;
  if (refused && !error.leftBefore) {
    if (needed) text = why;
    else if (confirmed > since.current.confirmed) text = `Confirmed. ${again}`;
    else text = `${why} ${again}`;
  }
  return {
    text,
    action:
      needed && action ? (
        <ReauthButtons
          action={action}
          secondaryAction={secondaryAction}
          testId="omega-reauth-note"
          variant="text"
        />
      ) : null,
  };
}

export default useReauthNote;
