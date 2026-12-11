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

// A SAML sign-in arrives as a one-time code that the auth guard redeems by
// POST (guard/auth-guard.jsx). No session is ever taken from the URL.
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

// Preserved export for backward compatibility; SAML codes are redeemed via POST.
export function bootstrapSamlSession() {
  return false;
}
