// Refusals of a social sign-in, as the callback reports them on its redirect
// to /auth/jwt/login?denied=true (futureagi/saml2_auth/views.py). A refused
// Google Marketplace sign-up whose onboarding can still finish goes to the
// sign-up page instead, with its onboarding_gcp_token. The page maps each
// refusal to fixed wording and a next step; it never shows text taken from the
// URL for a refusal it recognises.
export const OAUTH_DENIAL = {
  workEmailRequired: "work_email_required",
  callbackFailed: "oauth_callback_failed",
  cancelled: "authorization_cancelled",
  codeRejected: "code_rejected",
  emailUnverified: "email_unverified",
  accountInactive: "account_inactive",
  accountExists: "account_exists",
  marketplaceExpired: "marketplace_signup_expired",
};

// Wording per refusal. Where the callback already words the refusal, the text
// is the same, so the page reads the same whether or not it got a code.
const OAUTH_DENIAL_MESSAGES = {
  [OAUTH_DENIAL.workEmailRequired]:
    "Sign-up needs a work email address. The account you chose uses a personal address (such as Gmail), so no account was created.",
  // Kept word for word: the Google sign-in flow test looks for this text.
  [OAUTH_DENIAL.callbackFailed]: "Unable to process OAuth callback",
  [OAUTH_DENIAL.cancelled]: "Sign-in was cancelled. Please try again.",
  [OAUTH_DENIAL.codeRejected]:
    "This sign-in has expired or was already used. Please sign in again.",
  [OAUTH_DENIAL.emailUnverified]:
    "Your provider has not verified this account's email address, so we cannot sign you in with it.",
  [OAUTH_DENIAL.accountInactive]:
    "Your account is inactive. Please contact your administrator.",
  [OAUTH_DENIAL.accountExists]: "An account with this email already exists",
  [OAUTH_DENIAL.marketplaceExpired]:
    "This Google Cloud Marketplace sign-up link has expired or was already used.",
};

// reason_code values the callback may send, mapped to a refusal. code_missing
// without a cancel is a broken round trip, so it reads as a failed callback.
const OAUTH_REASON_CODES = new Map([
  ...Object.values(OAUTH_DENIAL).map((code) => [code, code]),
  ["code_missing", OAUTH_DENIAL.callbackFailed],
]);

// The callback's own texts (base64 `reason`), for redirects without a code.
const OAUTH_REASON_TEXTS = new Map([
  ["Unable to process OAuth callback", OAUTH_DENIAL.callbackFailed],
  ["Please sign up with your work email address.", OAUTH_DENIAL.workEmailRequired],
  ["Sign-in was cancelled. Please try again.", OAUTH_DENIAL.cancelled],
  [
    "This sign-in has expired or was already used. Please sign in again.",
    OAUTH_DENIAL.codeRejected,
  ],
  [
    "Your account is inactive. Please contact your administrator.",
    OAUTH_DENIAL.accountInactive,
  ],
  ["An account with this email already exists", OAUTH_DENIAL.accountExists],
]);

// Refusals the user can fix by starting the same sign-in again.
export const RETRYABLE_DENIALS = new Set([
  OAUTH_DENIAL.callbackFailed,
  OAUTH_DENIAL.cancelled,
  OAUTH_DENIAL.codeRejected,
]);

// Django's urlsafe_base64_encode: "-" and "_" for "+" and "/", no padding.
export const decodeReason = (encoded) => {
  if (!encoded) return "";
  try {
    const standard = encoded.replace(/-/g, "+").replace(/_/g, "/");
    const padded = standard + "=".repeat((4 - (standard.length % 4)) % 4);
    return atob(padded);
  } catch {
    return "";
  }
};

/**
 * The refusal a sign-in page's URL carries, as { kind, message }, or null
 * when the URL holds no refusal this page recognises. A known reason_code
 * wins over the text; the text is only compared, never shown.
 */
export const getOAuthDenial = (params) => {
  if (params.get("denied") !== "true") return null;
  const kind =
    OAUTH_REASON_CODES.get(params.get("reason_code")) ??
    OAUTH_REASON_TEXTS.get(decodeReason(params.get("reason")));
  return kind ? { kind, message: OAUTH_DENIAL_MESSAGES[kind] } : null;
};

export const CONTACT_US_URL = "https://futureagi.com/contact-us";

export const WORK_ACCOUNT_SOCIAL_NOTICE =
  "Signing up with Google or GitHub needs an account with a work email address. Personal addresses such as Gmail can't be used to create an account.";

// Next steps on the sign-up page after a refused Google Marketplace sign-up
// whose onboarding can still finish there.
export const MARKETPLACE_RESUME_NOTICE =
  "Your Google Cloud Marketplace sign-up is still open. To finish it, continue with Google or GitHub again, or sign up with your name and email.";
export const MARKETPLACE_OTHER_ACCOUNT_NOTICE =
  "Your Google Cloud Marketplace sign-up is still open. To finish it, continue with a different Google or GitHub account, or sign up with a different email address.";
// Next step on the login page when the onboarding could not be kept.
export const MARKETPLACE_LINK_NOTICE =
  "To finish your Google Cloud Marketplace sign-up, go back to Google Cloud Marketplace and open your sign-up link again. Signing in here won't finish it.";

const DENIAL_PARAMS = ["denied", "reason", "reason_code"];

// A page's query without its refusal, for a link to another page: the refusal
// belongs to the page that shows it. Any other query is kept as it is.
export const withoutDenial = (search) => {
  const params = new URLSearchParams(search);
  if (!DENIAL_PARAMS.some((key) => params.has(key))) return search;
  DENIAL_PARAMS.forEach((key) => params.delete(key));
  const query = params.toString();
  return query ? `?${query}` : "";
};

const SOCIAL_PROVIDER_KEY = "oauthProvider";
const SOCIAL_PROVIDERS = new Set(["google", "github"]);
// Set while the last social sign-in started in this tab is a Google
// Marketplace sign-up. Only that fact is kept, never the onboarding token.
const MARKETPLACE_SIGNUP_KEY = "oauthMarketplaceSignup";
const MARKETPLACE_SIGNUP = "gcp";

// The provider of the last social sign-in started in this tab, so a refused
// callback can offer "Try again" with the same provider.
export const rememberSocialProvider = (provider) => {
  try {
    if (SOCIAL_PROVIDERS.has(provider)) {
      sessionStorage.setItem(SOCIAL_PROVIDER_KEY, provider);
      sessionStorage.removeItem(MARKETPLACE_SIGNUP_KEY);
    }
  } catch {
    // Storage can be unavailable (private mode); the page then offers no retry.
  }
};

// A Google Marketplace sign-up carries its onboarding token, which a retry
// from the login page cannot send, so it leaves no provider to retry. When
// its callback cannot tell which sign-in it ended, the login page uses this
// to send the buyer back to their Marketplace link.
export const rememberMarketplaceSignup = () => {
  try {
    sessionStorage.removeItem(SOCIAL_PROVIDER_KEY);
    sessionStorage.setItem(MARKETPLACE_SIGNUP_KEY, MARKETPLACE_SIGNUP);
  } catch {
    // Storage can be unavailable (private mode); nothing is remembered.
  }
};

export const marketplaceSignupStarted = () => {
  try {
    return (
      sessionStorage.getItem(MARKETPLACE_SIGNUP_KEY) === MARKETPLACE_SIGNUP
    );
  } catch {
    return false;
  }
};

export const lastSocialProvider = () => {
  try {
    const provider = sessionStorage.getItem(SOCIAL_PROVIDER_KEY);
    return SOCIAL_PROVIDERS.has(provider) ? provider : null;
  } catch {
    return null;
  }
};
