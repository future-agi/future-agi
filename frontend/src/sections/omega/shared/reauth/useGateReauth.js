import { useEffect, useRef } from "react";

import { isReauthNeeded } from "../omegaStates";
import { useOmegaReauth } from "./reauthContext";

/**
 * For the page's gate: what its panel offers a session that has to confirm, or
 * null while the owner knows of no such need (the panel then asks again as for
 * any other failure). Once it is confirmed, the gate looks again by itself.
 */
export function useGateReauth({ state, recheck }) {
  const { needed, confirmed, copy, action, secondaryAction } = useOmegaReauth();
  const waits = isReauthNeeded({ state });
  const seen = useRef(confirmed);
  useEffect(() => {
    if (seen.current === confirmed) return;
    seen.current = confirmed;
    if (waits) recheck();
  }, [confirmed, waits, recheck]);
  return needed ? { copy, action, secondaryAction } : null;
}
