import { useSyncExternalStore } from "react";

import {
  heldAccessToken,
  shownAccessToken,
  subscribeAccessTokens,
} from "./accessTokens";

/** The token this tab holds for a deployment, or null. */
export function useAccessToken(id) {
  return useSyncExternalStore(subscribeAccessTokens, () =>
    id ? heldAccessToken(id) : null,
  );
}

/** The same, until the person has put the shown token away. */
export function useShownAccessToken(id) {
  return useSyncExternalStore(subscribeAccessTokens, () =>
    id ? shownAccessToken(id) : null,
  );
}
