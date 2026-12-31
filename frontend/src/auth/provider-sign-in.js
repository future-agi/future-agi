// A new sign-in with the social provider the session came from, in one click.
//
// The provider's address is asked for first, while the person is still signed
// in: if there is none, they get the ordinary sign-in page. Only then is this
// tab signed out, since a page that is still signed in does not redeem the code
// the provider comes back with.
import { markAuthMethodPending } from "src/auth/last-auth-method";
import { signOutToSignIn } from "src/auth/sign-out";
import { rememberSocialProvider } from "src/sections/auth/jwt/social-signup";
import { getSsoRedirectUrl } from "src/sections/auth/jwt/sso-redirect";
import axios, { endpoints } from "src/utils/axios";

export const SOCIAL_PROVIDER_NAMES = Object.freeze({
  google: "Google",
  github: "GitHub",
  microsoft: "Microsoft",
});

// Leaving the page can cancel the sign-out request, so it gets a moment.
const SIGN_OUT_WAIT_MS = 1_500;
const START_TIMEOUT_MS = 10_000;

/**
 * @param {string} provider  a key of SOCIAL_PROVIDER_NAMES
 * @param {object} options
 * @param {() => Promise<void>} options.logout
 * @param {Function} options.navigate
 * @param {string} options.returnTo  the page of this app to come back to
 */
export async function signInAgainWith(
  provider,
  { logout, navigate, returnTo },
) {
  let url = null;
  try {
    // withCredentials keeps the cookie that ties the provider's callback to
    // this browser.
    const { data } = await axios.get(endpoints.auth.service(provider), {
      withCredentials: true,
      timeout: START_TIMEOUT_MS,
    });
    url = getSsoRedirectUrl(data);
  } catch {
    url = null;
  }
  const signedOut = signOutToSignIn(logout, navigate, { returnTo });
  if (!url) return;
  // After the sign-out, which drops the return path of the session it ends.
  localStorage.setItem("redirectUrl", returnTo);
  markAuthMethodPending(provider);
  rememberSocialProvider(provider);
  await Promise.race([
    signedOut,
    new Promise((resolve) => setTimeout(resolve, SIGN_OUT_WAIT_MS)),
  ]);
  window.location.assign(url);
}
