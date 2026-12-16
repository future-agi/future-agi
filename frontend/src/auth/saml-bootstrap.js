import axios, { endpoints } from "src/utils/axios";
import { clearRefreshCredential } from "src/auth/context/jwt/refresh-credential";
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
const OAUTH_HANDOFF_KEY = "fai_oauth_handoff";
const HANDOFF_REDEEM_PATH = "/accounts/handoff/redeem/";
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

let pendingHandoffPromise = null;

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

export async function redeemSsoHandoff(code, kind) {
  const url = endpoints?.auth?.handoffRedeem || HANDOFF_REDEEM_PATH;
  const response = await axios.post(
    url,
    { code, kind },
    {
      withCredentials: true,
      // HandoffRedeemView accepts only the one-time code + binder cookie.
      headers: { Authorization: "" },
    },
  );
  const access = response?.data?.access;
  if (typeof access !== "string" || !access) {
    throw new Error("Handoff exchange returned no access token.");
  }
  localStorage.setItem("accessToken", access);
  clearRefreshCredential();
  if (axios?.defaults?.headers?.common) {
    axios.defaults.headers.common.Authorization = `Bearer ${access}`;
  }
  return access;
}

export function hasPendingSsoHandoff() {
  return pendingHandoffPromise !== null;
}

export async function awaitPendingSsoHandoff() {
  if (!pendingHandoffPromise) return null;
  try {
    return await pendingHandoffPromise;
  } catch {
    sessionStorage.removeItem(SAML_NEXT_KEY);
    sessionStorage.removeItem(OAUTH_HANDOFF_KEY);
    return null;
  }
}

export function bootstrapSamlSession() {
  const query = new URLSearchParams(window.location.search);
  const code = query.get("sso_code");
  if (!code) {
    pendingHandoffPromise = null;
    return false;
  }

  const isSaml = query.get("auth") === "saml";
  const kind = isSaml ? "saml" : "sso";

  if (isSaml) {
    const generation = crypto.randomUUID();
    sessionStorage.setItem(SAML_AUTH_GENERATION_KEY, generation);
    localStorage.setItem(SAML_AUTH_GENERATION_KEY, generation);
    localStorage.removeItem("redirectUrl");
  }

  localStorage.removeItem("accessToken");
  clearRefreshCredential();
  localStorage.removeItem("rememberMe");
  localStorage.removeItem("sosMode");

  SESSION_KEYS_TO_CLEAR.forEach((key) => sessionStorage.removeItem(key));
  sessionStorage.removeItem(SAML_NEXT_KEY);
  sessionStorage.removeItem(OAUTH_HANDOFF_KEY);

  if (axios?.defaults?.headers?.common) {
    delete axios.defaults.headers.common["X-Organization-Id"];
    delete axios.defaults.headers.common["X-Workspace-Id"];
    delete axios.defaults.headers.common.Authorization;
  }

  const next = query.get("next");
  if (isSaml) {
    if (isSafeSamlNext(next)) {
      sessionStorage.setItem(SAML_NEXT_KEY, next);
    }
  } else {
    sessionStorage.setItem(OAUTH_HANDOFF_KEY, "1");
    if (query.get("is_new_user") === "true") {
      localStorage.setItem("isNewOAuthSignup", "1");
      localStorage.setItem("isNewOAuthSignupAt", String(Date.now()));
    }
    if (!localStorage.getItem("redirectUrl") && isSafeSamlNext(next)) {
      localStorage.setItem("redirectUrl", next);
    }
  }

  ["sso_code", "auth", "next", "is_new_user"].forEach((param) =>
    query.delete(param),
  );
  const remaining = query.toString();
  const nextLocation = `${window.location.pathname}${
    remaining ? `?${remaining}` : ""
  }${window.location.hash}`;
  history.replaceState(null, "", nextLocation);

  pendingHandoffPromise = redeemSsoHandoff(code, kind);
  // Avoid unhandled rejection warnings before initialize() awaits the exchange.
  pendingHandoffPromise.catch(() => {});
  return true;
}
