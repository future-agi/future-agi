/**
 * The sign-in link AuthGuard sends a signed-out visitor to: `loginPath` with
 * returnTo set to the page they asked for (`pathname` and `search` as the
 * address has them). The returnTo value is encoded exactly once
 * (encodeURIComponent of the path and query as written); GuestGuard and the
 * login view read it with URLSearchParams, which decodes it once, so the page
 * comes back as it was, every query value included. A query value inside
 * returnTo (the Skills ?search=) keeps its own encoding there: one level of
 * encoding is what tells the inner "&" and "=" from returnTo's own, so the
 * search text survives the sign-in round trip.
 *
 * Telemetry drops PAGE_FREE_TEXT_QUERY_KEYS parameters inside returnTo too,
 * at any encoding depth (withoutFreeTextQuery in saml-telemetry-urls.js), and
 * Replay is held while this link is the address (isReplayHeldUrl in
 * replay-route-guard.js).
 */
export function loginHrefWithReturnTo(
  loginPath,
  { pathname = "", search = "" } = {},
) {
  return `${loginPath}?returnTo=${encodeURIComponent(`${pathname}${search}`)}`;
}
