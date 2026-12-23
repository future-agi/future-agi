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
import {
  isValidChallengeToken,
  storeTwoFactorChallenge,
} from "src/utils/twoFactorChallenge";
import { paths } from "src/routes/paths";
import { hasPendingProviderSignIn } from "./last-auth-method";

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

// Stores the session an SSO sign-in ended with. It has no refresh token of its
// own, so a cookie left by an earlier sign-in must not renew it.
function storeSsoSession(access) {
  localStorage.setItem("accessToken", access);
  clearRefreshCredential();
  if (axios?.defaults?.headers?.common) {
    axios.defaults.headers.common.Authorization = `Bearer ${access}`;
  }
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
  storeSsoSession(access);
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

const HANDOFF_URL_PARAMS = ["sso_code", "sso_token", "auth", "next", "is_new_user"];
const TWO_FACTOR_URL_PARAMS = [
  "requires_two_factor",
  "challenge_token",
  "methods",
  "next",
  "auth",
];

// Drops the previous browser session before a new SSO sign-in.
function resetBrowserSession() {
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
}

// Removes the named params from the query and the fragment and replaces the
// location, at `pathname` when given. The query and the fragment are kept
// as they were unless they carried one of the names; then only their other
// params are kept. Without any of the names (and no new path) nothing changes.
export function replaceLocationWithout(
  names,
  pathname = window.location.pathname,
) {
  const query = new URLSearchParams(window.location.search);
  const hash = new URLSearchParams(
    (window.location.hash || "").replace(/^#/, ""),
  );
  const queryHadParams = names.some((name) => query.has(name));
  const hashHadParams = names.some((name) => hash.has(name));
  if (
    !queryHadParams &&
    !hashHadParams &&
    pathname === window.location.pathname
  ) {
    return;
  }

  let nextSearch = window.location.search || "";
  if (queryHadParams) {
    names.forEach((name) => query.delete(name));
    const remaining = query.toString();
    nextSearch = remaining ? `?${remaining}` : "";
  }
  let nextHash = window.location.hash || "";
  if (hashHadParams) {
    names.forEach((name) => hash.delete(name));
    const remaining = hash.toString();
    nextHash = remaining ? `#${remaining}` : "";
  }
  window.history.replaceState(null, "", `${pathname}${nextSearch}${nextHash}`);
}

// The return path after sign-in. A SAML sign-in replaces any stored
// redirectUrl (and keeps `next` under `samlNextKey` in sessionStorage when
// given); other providers keep an earlier redirectUrl and fill only an empty
// one.
function rememberSafeNext(next, isSaml, { samlNextKey } = {}) {
  if (isSaml) {
    localStorage.removeItem("redirectUrl");
    if (!isSafeSamlNext(next)) return;
    if (samlNextKey) {
      sessionStorage.setItem(samlNextKey, next);
    } else {
      localStorage.setItem("redirectUrl", next);
    }
    return;
  }
  if (!localStorage.getItem("redirectUrl") && isSafeSamlNext(next)) {
    localStorage.setItem("redirectUrl", next);
  }
}

// Marks a new SAML sign-in, so other tabs drop the session it replaces and an
// in-flight refresh is not applied.
function bumpSamlAuthGeneration() {
  const generation = crypto.randomUUID();
  sessionStorage.setItem(SAML_AUTH_GENERATION_KEY, generation);
  localStorage.setItem(SAML_AUTH_GENERATION_KEY, generation);
}

// An SSO or social sign-in for an account with a second factor arrives with a
// challenge instead of a code: keep it for the two-factor page and go there.
// A token not in the API's format only has the params stripped in place.
function arriveWithTwoFactorChallenge(param) {
  const challengeToken = param("challenge_token");
  if (!isValidChallengeToken(challengeToken)) {
    replaceLocationWithout(TWO_FACTOR_URL_PARAMS);
    return;
  }

  const isSaml = param("auth") === "saml";
  if (isSaml) bumpSamlAuthGeneration();

  resetBrowserSession();

  storeTwoFactorChallenge({
    challengeToken,
    methods: (param("methods") || "").split(",").filter(Boolean),
  });

  // The two-factor page reads only redirectUrl.
  rememberSafeNext(param("next"), isSaml);

  replaceLocationWithout(TWO_FACTOR_URL_PARAMS, paths.auth.jwt.twoFactor);
}

export function bootstrapSamlSession() {
  // Handoff parameters may arrive in the URL fragment or the query string;
  // the fragment wins and both are cleared.
  const hash = new URLSearchParams(
    (window.location.hash || "").replace(/^#/, ""),
  );
  const query = new URLSearchParams(window.location.search);
  const param = (name) => hash.get(name) ?? query.get(name);
  const code = param("sso_code");
  // Temporary: a sign-in started by a page loaded before one-time codes, or
  // answered by an API from before them, ends with the session itself in the
  // query. The provider's redirect loads the current app whatever page started
  // the sign-in, so it can arrive here. It counts only in a browser that has
  // just started a provider sign-in: opening a link that carries a token must
  // not sign anyone in.
  const legacyToken =
    !code && hasPendingProviderSignIn() ? query.get("sso_token") : null;
  if (!code && !legacyToken) {
    pendingHandoffPromise = null;
    if (param("requires_two_factor") === "true") {
      arriveWithTwoFactorChallenge(param);
    }
    return false;
  }

  const isSaml = param("auth") === "saml";
  const kind = isSaml ? "saml" : "sso";

  if (isSaml) bumpSamlAuthGeneration();

  resetBrowserSession();

  rememberSafeNext(param("next"), isSaml, { samlNextKey: SAML_NEXT_KEY });
  if (!isSaml) {
    sessionStorage.setItem(OAUTH_HANDOFF_KEY, "1");
    if (param("is_new_user") === "true") {
      localStorage.setItem("isNewOAuthSignup", "1");
      localStorage.setItem("isNewOAuthSignupAt", String(Date.now()));
    }
  }

  replaceLocationWithout(HANDOFF_URL_PARAMS);

  if (legacyToken) {
    pendingHandoffPromise = null;
    storeSsoSession(legacyToken);
    return true;
  }

  pendingHandoffPromise = redeemSsoHandoff(code, kind);
  // Avoid unhandled rejection warnings before initialize() awaits the exchange.
  pendingHandoffPromise.catch(() => {});
  return true;
}
