import { useCallback } from "react";
import { useLocation, useNavigate } from "react-router-dom";

import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { signOutToSignIn } from "src/auth/sign-out";

/**
 * Opens the sign-in page, with the way back to this one. It signs out first:
 * the sign-in page sends whoever is still signed in straight back.
 */
export function useSignInAgain() {
  const { pathname, search, hash } = useLocation();
  const navigate = useNavigate();
  const { logout } = useSafeAuthContext();
  return useCallback(
    () =>
      signOutToSignIn(logout, navigate, {
        returnTo: `${pathname}${search}${hash}`,
      }),
    [logout, navigate, pathname, search, hash],
  );
}
