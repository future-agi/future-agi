import React from "react";
import PropTypes from "prop-types";
import { useMemo, useEffect, useReducer, useCallback, useRef } from "react";

import axios, { endpoints } from "src/utils/axios";
import axiosPackage from "axios";
import { HOST_API } from "src/config-global";

import { AuthContext } from "./auth-context";
import { confirmPendingAuthMethod } from "../../last-auth-method";
import {
  adoptRefreshCookie,
  clearTokens,
  dropSosRefreshToken,
  getLegacyRefreshToken,
  setRememberMe,
  setSession,
} from "./utils";
import { identifyPostHogUser, resetPostHogUser } from "src/utils/PostHog";
import { useQueryClient } from "@tanstack/react-query";
import { setUser } from "@sentry/react";
import logger from "src/utils/logger";
import { resetAllUserStores } from "src/utils/auth/clearStores";
import {
  SS_KEY_ORG_DISPLAY_NAME,
  SS_KEY_ORG_ID,
  SS_KEY_ORG_LEVEL,
  SS_KEY_ORG_NAME,
  SS_KEY_ORG_ROLE,
  SS_KEY_USER_ID,
} from "src/utils/sessionKeys";
import { clearTwoFactorChallenge } from "src/utils/twoFactorChallenge";
import {
  awaitPendingSsoHandoff,
  hasPendingSsoHandoff,
  SAML_AUTH_GENERATION_KEY,
  SESSION_KEYS_TO_CLEAR,
} from "src/auth/saml-bootstrap";
import {
  bootstrapCurrentUser,
  isSessionReplaced,
} from "src/auth/bootstrap-current-user";
import {
  askAgainLater,
  isTooManyRequests,
  startupWaitMs,
} from "src/auth/startup-wait";
import { recordWsUidCapability } from "src/components/websocket/open-authenticated-socket";

// Helper to decode JWT and extract user ID (without verification)
function decodeTokenUserId(token) {
  if (!token) return null;
  try {
    const base64Url = token.split(".")[1];
    const base64 = base64Url.replace(/-/g, "+").replace(/_/g, "/");
    const jsonPayload = decodeURIComponent(
      window
        .atob(base64)
        .split("")
        .map((c) => `%${`00${c.charCodeAt(0).toString(16)}`.slice(-2)}`)
        .join(""),
    );
    const payload = JSON.parse(jsonPayload);
    return payload.user_id || payload.sub || null;
  } catch {
    return null;
  }
}

// Pin the backend-resolved org before `user` reaches the tree, so no consumer
// can fire an org-scoped request before the org is known.
export function pinResolvedOrganization(user) {
  const org = user?.organization;
  const orgId = org?.id || sessionStorage.getItem(SS_KEY_ORG_ID);
  if (!orgId) return null;

  const previousOrgId = sessionStorage.getItem(SS_KEY_ORG_ID);
  sessionStorage.setItem(SS_KEY_ORG_ID, orgId);
  if (org?.id) {
    const orgChanged = previousOrgId !== org.id;
    const put = (key, value) => {
      if (value != null && value !== "")
        sessionStorage.setItem(key, String(value));
      else if (orgChanged) sessionStorage.removeItem(key);
    };
    put(SS_KEY_ORG_NAME, org.name);
    put(SS_KEY_ORG_DISPLAY_NAME, org.display_name);
    put(SS_KEY_ORG_ROLE, user?.organization_role);
    put(SS_KEY_ORG_LEVEL, user?.org_level);
  }
  return orgId;
}

const initialState = {
  user: null,
  loading: true,
  // Set while the start-up read waits after a 429 (src/auth/startup-wait.js):
  // how long this wait is, in ms. The state is still loading then, never
  // signed out.
  startupWait: null,
};

// The start-up read: `run` counts its calls, so an older one starts no wait;
// `stop` drops the wait that is on.
const newStartup = () => ({ run: 0, stop: () => {} });
const endStartupWait = (startup) => {
  startup.current.run += 1;
  startup.current.stop();
};

const reducer = (state, action) => {
  switch (action.type) {
    case "INITIAL":
      return {
        ...state,
        loading: false,
        startupWait: null,
        user: action.payload.user,
      };
    case "WAIT":
      return {
        ...state,
        loading: true,
        startupWait: action.payload.waitMs,
        user: null,
      };
    // Signed in or out: the start-up read has nothing left to say.
    case "LOGIN":
    case "REGISTER":
      return {
        ...state,
        loading: false,
        startupWait: null,
        user: action.payload.user,
      };
    case "LOGOUT":
      return { ...state, loading: false, startupWait: null, user: null };
    case "UPDATE":
      return { ...state, user: { ...state.user, ...action.payload.user } };
    default:
      return state;
  }
};

// ----------------------------------------------------------------------

const STORAGE_KEY = "accessToken";
export const AUTH_ACCOUNT_ID_KEY = "fai_auth_account_id";

// Read the signed-in user for the stored session. The read asks for the tab's
// pinned organization, so the backend does not answer for whichever org was
// last switched to in another tab. When the stored session changes during the
// read (another sign-in, a sign-out, or a renewed token), that answer is set
// aside and the session stored then is read once more.
async function readStoredSession(accessToken) {
  try {
    return await bootstrapCurrentUser(accessToken);
  } catch (error) {
    if (!isSessionReplaced(error)) throw error;
    const storedNow = localStorage.getItem(STORAGE_KEY);
    return storedNow ? bootstrapCurrentUser(storedNow) : null;
  }
}

export function AuthProvider({ children }) {
  const [state, dispatch] = useReducer(reducer, initialState);
  const queryClient = useQueryClient();

  // A sign-in method the user started becomes "last used" once a session
  // exists (see src/auth/last-auth-method.js).
  useEffect(() => {
    if (state.user) confirmPendingAuthMethod();
  }, [state.user]);

  const startup = useRef(newStartup());

  const initialize = useCallback(async () => {
    endStartupWait(startup);
    const { run } = startup.current;
    try {
      if (hasPendingSsoHandoff()) {
        await awaitPendingSsoHandoff();
      }
      dropSosRefreshToken();
      const storedToken = localStorage.getItem(STORAGE_KEY);
      const current = storedToken ? await readStoredSession(storedToken) : null;

      if (current) {
        // The token the answer belongs to: after a renewed token it is the
        // renewed one, never the expired one read at the start.
        const { user, accessToken } = current;

        // The tab's account, read by the cross-tab user check and named in
        // every socket offer. Written for an org-less user too: an id left
        // from an earlier account in this tab would make the server refuse
        // every socket as another account's (4001).
        if (user?.id) {
          sessionStorage.setItem(SS_KEY_USER_ID, user.id);
          localStorage.setItem(AUTH_ACCOUNT_ID_KEY, String(user.id));
        } else {
          sessionStorage.removeItem(SS_KEY_USER_ID);
        }

        // Org-less user (removed from org) — still authenticated but flagged
        if (user?.requires_org_setup) {
          setSession(accessToken, null);
          dispatch({
            type: "INITIAL",
            payload: {
              user: { ...user, requires_org_setup: true, accessToken },
            },
          });
          return;
        }

        setSession(accessToken, pinResolvedOrganization(user));
        if (user?.remember_me) {
          setRememberMe(user.remember_me);
        }
        identifyPostHogUser(user);
        setUser({
          id: user?.id,
          email: user?.email,
        });

        dispatch({
          type: "INITIAL",
          payload: {
            user: {
              ...user,
              accessToken,
            },
          },
        });
      } else {
        dispatch({
          type: "INITIAL",
          payload: {
            user: null,
          },
        });
      }
    } catch (error) {
      if (isSessionReplaced(error)) {
        // The stored session changed again during the second read. The
        // session stored now is kept as it is (no sign-out); this tab shows as
        // signed out and does not adopt an answer read for an earlier session.
        dispatch({
          type: "INITIAL",
          payload: {
            user: null,
          },
        });
        return;
      }

      // Too many requests: the person is still signed in. Wait and read again.
      if (isTooManyRequests(error)) {
        if (run !== startup.current.run) return;
        const waitMs = startupWaitMs(error.retryAfterSeconds);
        startup.current.stop = askAgainLater(waitMs, initialize);
        dispatch({ type: "WAIT", payload: { waitMs } });
        return;
      }

      // Only clear session for authentication errors (401, 403) or specific user_not_found error
      // Don't clear session for network errors (no response) or server errors (5xx)
      if (
        error?.code === "user_not_found" ||
        error?.statusCode === 401 ||
        (error?.statusCode === 403 &&
          error?.config?.url?.includes("/accounts/user-info/"))
      ) {
        setSession(null);
        // The tab has no signed-in account now.
        sessionStorage.removeItem(SS_KEY_USER_ID);
      }

      dispatch({
        type: "INITIAL",
        payload: {
          user: null,
        },
      });
    }
  }, []);

  useEffect(() => {
    initialize();
    return () => endStartupWait(startup);
  }, [initialize]);

  // Cross-tab user change detection
  // When another tab logs in as a different user, force logout this tab
  useEffect(() => {
    const handleStorageChange = (event) => {
      if (event.key === SAML_AUTH_GENERATION_KEY) {
        queryClient.clear();
        SESSION_KEYS_TO_CLEAR.forEach((key) => sessionStorage.removeItem(key));
        endStartupWait(startup);
        dispatch({ type: "LOGOUT" });
        window.location.replace("/dashboard/develop");
        return;
      }

      // Handle cross-tab non-SAML account switches where opaque tokens carry
      // no client-readable user id.
      if (event.key === AUTH_ACCOUNT_ID_KEY) {
        const currentUserId = sessionStorage.getItem(SS_KEY_USER_ID);
        const newAccountId = event.newValue;
        if (currentUserId && newAccountId && currentUserId !== newAccountId) {
          logger.warn(
            "Different user detected in another tab. Forcing logout to prevent data leakage.",
          );
          queryClient.clear();
          sessionStorage.removeItem(SS_KEY_USER_ID);
          sessionStorage.setItem(
            "auth_error",
            "Another user logged in from a different tab. Please log in again.",
          );
          endStartupWait(startup);
          dispatch({ type: "LOGOUT" });
          window.location.href = "/auth/jwt/login";
        }
        return;
      }

      // Only handle accessToken changes from other tabs
      if (event.key !== STORAGE_KEY) return;

      const newToken = event.newValue;
      const currentUserId = sessionStorage.getItem(SS_KEY_USER_ID);

      // Token was cleared (logout in another tab)
      if (!newToken) {
        logger.info("Token cleared in another tab, logging out this tab");
        queryClient.clear();
        sessionStorage.removeItem(SS_KEY_USER_ID);
        endStartupWait(startup);
        dispatch({ type: "LOGOUT" });
        window.location.href = "/auth/jwt/login";
        return;
      }

      // Token changed - check if it's a different user (JWT claim or stored account id)
      const newUserId =
        decodeTokenUserId(newToken) || localStorage.getItem(AUTH_ACCOUNT_ID_KEY);

      if (currentUserId && newUserId && currentUserId !== newUserId) {
        // Different user logged in from another tab
        logger.warn(
          "Different user detected in another tab. Forcing logout to prevent data leakage.",
        );
        queryClient.clear();
        sessionStorage.removeItem(SS_KEY_USER_ID);
        sessionStorage.setItem(
          "auth_error",
          "Another user logged in from a different tab. Please log in again.",
        );
        endStartupWait(startup);
        dispatch({ type: "LOGOUT" });
        window.location.href = "/auth/jwt/login";
      }
    };

    window.addEventListener("storage", handleStorageChange);

    return () => {
      window.removeEventListener("storage", handleStorageChange);
    };
  }, [queryClient]);

  // LOGIN
  const login = useCallback(async (response) => {
    if (response.status !== 200) return;
    const { access: accessToken, refresh: refreshToken } = response.data;
    const userResponse = await axiosPackage.get(
      `${HOST_API}${endpoints.auth.me}`,
      {
        headers: {
          Authorization: `Bearer ${accessToken}`,
        },
      },
    );

    endStartupWait(startup);
    const user = userResponse.data;
    recordWsUidCapability(userResponse?.headers);

    setSession(accessToken, pinResolvedOrganization(user));
    // The API kept the refresh token in its HttpOnly cookie when the response
    // carries none. One still in the body is never stored.
    if (!refreshToken) {
      adoptRefreshCookie();
    }

    // Store user ID in sessionStorage and localStorage for cross-tab user detection
    sessionStorage.setItem(SS_KEY_USER_ID, user.id);
    if (user?.id) {
      localStorage.setItem(AUTH_ACCOUNT_ID_KEY, String(user.id));
    }

    identifyPostHogUser(user);
    setUser({
      id: user.id,
      email: user.email,
    });
    if (user?.remember_me) {
      setRememberMe(user.remember_me);
    }

    dispatch({
      type: "LOGIN",
      payload: {
        user: {
          ...user,
          accessToken,
        },
      },
    });
  }, []);

  const register = useCallback(async (payload) => {
    try {
      const data = { ...payload };

      const response = await axios.post(endpoints.auth.register, data);

      return response.data; // Return response so calling function can use it
    } catch (error) {
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Registration Error (expected)", error);
      } else {
        logger.error("Registration Error:", error);
      }
      throw error; // Ensure errors are caught by caller
    }
  }, []);

  const marketplaceRegister = useCallback(async (endpoint, payload) => {
    try {
      const data = { ...payload };

      const response = await axios.post(endpoint, data);

      return response.data; // Return response so calling function can use it
    } catch (error) {
      if (
        (error?.statusCode >= 400 && error?.statusCode < 500) ||
        error?.name === "NotAllowedError"
      ) {
        logger.info("Registration Error (expected)", error);
      } else {
        logger.error("Registration Error:", error);
      }
      throw error; // Ensure errors are caught by caller
    }
  }, []);

  // LOGOUT
  const logout = useCallback(async () => {
    endStartupWait(startup);
    try {
      const accessToken = localStorage.getItem(STORAGE_KEY);
      // A refresh token an older version of the app stored is sent with the
      // logout so the server retires it too; read it before the local tokens
      // are cleared. The API clears its cookie on logout.
      const refreshToken = getLegacyRefreshToken();
      setSession(null);
      clearTokens();
      resetPostHogUser();
      clearTwoFactorChallenge();
      sessionStorage.removeItem(SS_KEY_USER_ID);
      localStorage.removeItem(AUTH_ACCOUNT_ID_KEY);
      localStorage.removeItem("initial-render"); // Clear flag so next login triggers redirect logic
      // A return path stored for this session must not steer the next login.
      localStorage.removeItem("redirectUrl");
      resetAllUserStores();
      dispatch({
        type: "LOGOUT",
      });
      await axios.post(
        endpoints.auth.logout,
        refreshToken ? { refresh: refreshToken } : {},
        {
          headers: {
            Authorization: `Bearer ${accessToken}`,
          },
        },
      );
    } catch (error) {
      logger.error("Logout Error:", error);
      throw error; // Ensure errors are caught by caller
    } finally {
      // Also when the logout request fails (expired token, network error):
      // the tab is signed out either way, and the next account signed in on
      // it must not get the previous account's cached responses.
      queryClient.clear();
    }
  }, [queryClient]);

  const updateUserData = useCallback((userData) => {
    try {
      dispatch({
        type: "UPDATE",
        payload: {
          user: { ...userData },
        },
      });
    } catch (error) {
      logger.error("Update user data Error:", error);
      throw error; // Ensure errors are caught by caller
    }
  }, []);

  // Re-reads user-info into context. Unlike initialize(), a failure rejects
  // and leaves the current user in place.
  const refreshUser = useCallback(async () => {
    const { data } = await axios.get(endpoints.auth.me);
    // Signed out while the request was in flight: do not revive the user.
    if (!localStorage.getItem(STORAGE_KEY)) return data;
    dispatch({ type: "UPDATE", payload: { user: data } });
    return data;
  }, []);

  // ----------------------------------------------------------------------

  const { user, loading, startupWait } = state;

  const checkAuthenticated = user ? "authenticated" : "unauthenticated";

  const status = loading ? "loading" : checkAuthenticated;

  const memoizedValue = useMemo(
    () => ({
      user: user,
      method: "jwt",
      loading: status === "loading",
      startupWait,
      authenticated: status === "authenticated",
      unauthenticated: status === "unauthenticated",
      role: user?.default_workspace_role || user?.organization_role,
      orgLevel: user?.org_level ?? null,
      wsLevel: user?.ws_level ?? null,
      effectiveLevel: user?.effective_level ?? null,
      //
      login,
      register,
      logout,
      initialize,
      updateUserData,
      refreshUser,
      marketplaceRegister,
    }),
    [
      user,
      status,
      startupWait,
      login,
      register,
      logout,
      initialize,
      updateUserData,
      refreshUser,
      marketplaceRegister,
    ],
  );

  return (
    <AuthContext.Provider value={memoizedValue}>
      {children}
    </AuthContext.Provider>
  );
}

AuthProvider.propTypes = {
  children: PropTypes.node,
};
