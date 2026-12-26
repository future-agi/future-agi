// The web app never sees its refresh token. The API keeps it in an HttpOnly
// cookie, fi_refresh, for requests that send the token-transport header, and
// only those requests can use it (futureagi/accounts/middleware/
// refresh_cookie.py). src/utils/axios.js adds the header to the calls that
// start, renew or end a session.
//
// This module has no imports, so the auth guard and the SAML bootstrap can use
// it without loading the API client.

export const TOKEN_TRANSPORT_HEADER = "X-FI-Token-Transport";
export const TOKEN_TRANSPORT_COOKIE = "cookie";
// Sent when a provider sign-in starts: this page redeems a one-time code, so
// the API never puts the session token in the address it redirects to
// (futureagi/saml2_auth/oauth_state.py).
export const TOKEN_TRANSPORT_CODE = "code";

// Not a secret: it only records that the API set the cookie for this session.
const REFRESH_COOKIE_MARKER_KEY = "fai_refresh_cookie";
// A refresh token stored by an older version of the app. The next refresh
// sends it once, the API moves it into the cookie, and it is deleted.
const LEGACY_REFRESH_TOKEN_KEY = "refreshToken";

export const isSosMode = () => Boolean(localStorage.getItem("sosMode"));

export const getLegacyRefreshToken = () =>
  localStorage.getItem(LEGACY_REFRESH_TOKEN_KEY);

// Whether this session can renew its access token. A support (SOS) session
// never renews: it ends when its access token expires, and the browser's
// cookie belongs to the operator's own session.
export const hasRefreshCredential = () =>
  !isSosMode() &&
  (localStorage.getItem(REFRESH_COOKIE_MARKER_KEY) === "1" ||
    Boolean(getLegacyRefreshToken()));

// Call after a response for which the API set the cookie: a sign-in that came
// back without a refresh token in its body, or a refresh.
export const adoptRefreshCookie = () => {
  localStorage.setItem(REFRESH_COOKIE_MARKER_KEY, "1");
  localStorage.removeItem(LEGACY_REFRESH_TOKEN_KEY);
};

// For sessions that have no refresh token of their own (SSO, SAML) and on
// sign-out: a cookie left by an earlier sign-in must not renew them.
export const clearRefreshCredential = () => {
  localStorage.removeItem(REFRESH_COOKIE_MARKER_KEY);
  localStorage.removeItem(LEGACY_REFRESH_TOKEN_KEY);
};

// A support session gets no refresh token; one the SOS page stored is removed,
// never moved into the cookie.
export const dropSosRefreshToken = () => {
  if (isSosMode()) localStorage.removeItem(LEGACY_REFRESH_TOKEN_KEY);
};
