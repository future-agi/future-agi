import axiosInstance, { endpoints } from "src/utils/axios";

// AWS Marketplace "Launch software" sends an existing customer to the sign-in
// page with a single-use link code in the address fragment
// (#aws_link_code=...), which the browser never sends with the page request.
// A code in the query (?aws_link_code=...) is read the same way. The code is
// not a session: it only lets the signed-in user link the subscription to
// their organization. It is moved out of the address bar into sessionStorage
// before the app renders, so it survives sign-in (password, 2FA, or an
// OAuth/SSO round-trip in the same tab) and stays out of history and
// analytics. Once the user is signed in, AuthGuard claims it.

export const AWS_LINK_CODE_PARAM = "aws_link_code";
export const AWS_LINK_CODE_STORAGE_KEY = "fai_aws_marketplace_link_code";

const MAX_CODE_LENGTH = 128;

export function captureAwsMarketplaceLinkCode() {
  let url;
  try {
    url = new URL(window.location.href);
  } catch {
    return false;
  }
  const fragment = new URLSearchParams(url.hash.replace(/^#/, ""));
  const inFragment = fragment.has(AWS_LINK_CODE_PARAM);
  if (!inFragment && !url.searchParams.has(AWS_LINK_CODE_PARAM)) return false;

  const source = inFragment ? fragment : url.searchParams;
  const code = source.get(AWS_LINK_CODE_PARAM) || "";
  if (url.searchParams.has(AWS_LINK_CODE_PARAM)) {
    url.searchParams.delete(AWS_LINK_CODE_PARAM);
  }
  let hash = url.hash;
  if (inFragment) {
    fragment.delete(AWS_LINK_CODE_PARAM);
    const rest = fragment.toString();
    hash = rest ? `#${rest}` : "";
  }
  window.history.replaceState(
    window.history.state,
    "",
    `${url.pathname}${url.search}${hash}`,
  );

  if (!code || code.length > MAX_CODE_LENGTH) return false;
  try {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, code);
  } catch {
    return false;
  }
  return true;
}

// Whether this tab holds a code that has not been claimed yet.
export function hasPendingAwsMarketplaceLink() {
  try {
    return Boolean(sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY));
  } catch {
    return false;
  }
}

let claimInFlight = null;

// Returns "linked", "refused", or null when there is nothing to claim.
// The code is removed before the request: the server accepts it once.
export function claimPendingAwsMarketplaceLink() {
  if (claimInFlight) return claimInFlight;

  let code = null;
  try {
    code = sessionStorage.getItem(AWS_LINK_CODE_STORAGE_KEY);
    sessionStorage.removeItem(AWS_LINK_CODE_STORAGE_KEY);
  } catch {
    return Promise.resolve(null);
  }
  if (!code) return Promise.resolve(null);

  claimInFlight = axiosInstance
    .post(endpoints.auth.awsLaunchClaim, { code })
    .then(() => "linked")
    .catch(() => "refused")
    .finally(() => {
      claimInFlight = null;
    });
  return claimInFlight;
}
