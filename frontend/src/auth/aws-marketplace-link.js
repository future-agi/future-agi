import axiosInstance, { endpoints } from "src/utils/axios";

// AWS Marketplace "Launch software" sends an existing customer to the sign-in
// page with a single-use link code (?aws_link_code=...). The code is not a
// session: it only lets the signed-in user link the subscription to their
// organization. It is moved out of the address bar into sessionStorage before
// the app renders, so it survives sign-in (password, 2FA, or an OAuth/SSO
// round-trip in the same tab) and stays out of history and analytics. Once
// the user is signed in, AuthGuard claims it.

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
  if (!url.searchParams.has(AWS_LINK_CODE_PARAM)) return false;

  const code = url.searchParams.get(AWS_LINK_CODE_PARAM) || "";
  url.searchParams.delete(AWS_LINK_CODE_PARAM);
  window.history.replaceState(
    window.history.state,
    "",
    `${url.pathname}${url.search}${url.hash}`,
  );

  if (!code || code.length > MAX_CODE_LENGTH) return false;
  try {
    sessionStorage.setItem(AWS_LINK_CODE_STORAGE_KEY, code);
  } catch {
    return false;
  }
  return true;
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
