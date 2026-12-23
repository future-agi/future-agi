import { useEffect, useMemo, useSyncExternalStore } from "react";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { currentScope } from "src/sections/omega/code/target";

import {
  accessTokenEntry,
  forgetAccessTokensOfOthers,
  subscribeAccessTokens,
} from "./accessTokens";

/** Whose access tokens this page may hold and show: the person signed in, in this organization. */
export function useTokenOwner() {
  const userId = useSafeAuthContext().user?.id ?? null;
  const { organizationId } = currentScope();
  return useMemo(() => ({ userId, organizationId }), [userId, organizationId]);
}

/**
 * What this tab holds for a deployment (accessTokenEntry), for the person
 * signed in now. Anything held for somebody else is dropped from the tab.
 */
export function useAccessTokenEntry(id) {
  const owner = useTokenOwner();
  const entry = useSyncExternalStore(subscribeAccessTokens, () =>
    id ? accessTokenEntry(id, owner) : null,
  );
  useEffect(() => forgetAccessTokensOfOthers(owner.userId), [owner.userId]);
  return entry;
}

/** The token this tab holds for a deployment and that can be used, or null. */
export function useAccessToken(id) {
  const entry = useAccessTokenEntry(id);
  return entry && !entry.unused ? entry.token : null;
}
