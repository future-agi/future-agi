import axios from "src/utils/axios";
import {
  SS_KEY_ORG_DISPLAY_NAME,
  SS_KEY_ORG_ID,
  SS_KEY_ORG_LEVEL,
  SS_KEY_ORG_NAME,
  SS_KEY_ORG_ROLE,
  SS_KEY_USER_ID,
  SS_KEY_WORKSPACE_DISPLAY_NAME,
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_NAME,
  SS_KEY_WORKSPACE_ORG_ID,
  SS_KEY_WORKSPACE_ROLE,
  SS_KEY_WS_LEVEL,
} from "src/utils/sessionKeys";

const SAML_NEXT_KEY = "fai_saml_next";
export const SAML_AUTH_GENERATION_KEY = "fai_auth_generation";

export const SESSION_KEYS_TO_CLEAR = [
  SS_KEY_ORG_ID,
  SS_KEY_ORG_NAME,
  SS_KEY_ORG_DISPLAY_NAME,
  SS_KEY_ORG_ROLE,
  SS_KEY_ORG_LEVEL,
  SS_KEY_USER_ID,
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_NAME,
  SS_KEY_WORKSPACE_DISPLAY_NAME,
  SS_KEY_WORKSPACE_ROLE,
  SS_KEY_WS_LEVEL,
  SS_KEY_WORKSPACE_ORG_ID,
];

export function isSafeSamlNext(next) {
  return (
    typeof next === "string" &&
    next.startsWith("/") &&
    !next.startsWith("//") &&
    !next.includes("\\") &&
    !next.includes("://") &&
    next.length <= 512
  );
}

// A new sign-in replaces any prior browser session before providers render:
// a new sign-in generation (other tabs sign out on it), the new access token,
// no organization or workspace pins and the new bearer on the API client.
export function replaceBrowserSession(accessToken) {
  const generation = crypto.randomUUID();
  sessionStorage.setItem(SAML_AUTH_GENERATION_KEY, generation);
  localStorage.setItem(SAML_AUTH_GENERATION_KEY, generation);

  localStorage.setItem("accessToken", accessToken);

  SESSION_KEYS_TO_CLEAR.forEach((key) => sessionStorage.removeItem(key));
  sessionStorage.removeItem(SAML_NEXT_KEY);

  delete axios.defaults.headers.common["X-Organization-Id"];
  delete axios.defaults.headers.common["X-Workspace-Id"];
  axios.defaults.headers.common.Authorization = `Bearer ${accessToken}`;
}

// Starts the session a SAML sign-in handoff returned (src/auth/
// handoff-redeem.js). The SAML session has no refresh token and does not
// carry over a remembered sign-in, a support session or a stored return path;
// a safe `next` is kept for the auth guard to open once signed in.
export function bootstrapSamlSession({ accessToken, next } = {}) {
  if (typeof accessToken !== "string" || !accessToken) return false;

  replaceBrowserSession(accessToken);
  localStorage.removeItem("refreshToken");
  localStorage.removeItem("rememberMe");
  localStorage.removeItem("sosMode");
  localStorage.removeItem("redirectUrl");

  if (isSafeSamlNext(next)) {
    sessionStorage.setItem(SAML_NEXT_KEY, next);
  }
  return true;
}
