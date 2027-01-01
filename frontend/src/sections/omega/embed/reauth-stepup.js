// The step-up calls behind Future AGI's re-confirm dialog (FA step-up
// contract). Re-auth goes through the server's step-up endpoints with the
// person's own browser access token (the host axios instance adds it); a
// step-up returns NO key. After a success there is exactly ONE
// POST /accounts/omega/session-exchange/ (the existing exchange), whose new
// key is what embed.reauthed carries.
//
// - No `reason` is sent to the server.
// - There is no SSO step-up here. It passes only when the provider proves a
//   sign-in made after it began, which a browser already signed in at Google
//   does not give.
// - Every path ends in {state: "done", token} or {state: "failed"}; a
//   cancellation is the dialog's, not this module's. No error text, status or
//   token is logged or returned beyond that.
// - The key lives only in the returned object: it is not stored, logged, or
//   added to the Console key pool.
import {
  browserSupportsWebAuthn as browserSupports,
  startAuthentication as browserStartAuthentication,
} from "@simplewebauthn/browser";

import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

import { createAssertionMinter } from "../console/session-assertion";

export const STEPUP_PASSWORD_PATH = apiPath("/accounts/step-up/password/");
export const STEPUP_PASSKEY_OPTIONS_PATH = apiPath(
  "/accounts/step-up/passkey/options/",
);
export const STEPUP_PASSKEY_PATH = apiPath("/accounts/step-up/passkey/");
export const STEPUP_STATUS_PATH = apiPath("/accounts/step-up/status/");
const STATUS_TIMEOUT_MS = 10_000;
// Every step-up endpoint refuses a session that an organization's single
// sign-on started (RequiresIndependentAuth), whatever the account holds.
const SINGLE_SIGN_ON_CODE = "saml_scoped_session";

// The methods this person's account can step up with, {password, passkey, sso},
// and `provider`: the social provider this session was signed in with, or null.
// `singleSignOn`: no method works in this session. Rejects when unreadable.
export async function readStepUpMethods() {
  let data;
  try {
    ({ data } = await axios.get(STEPUP_STATUS_PATH, {
      timeout: STATUS_TIMEOUT_MS,
    }));
  } catch (error) {
    if (error?.code !== SINGLE_SIGN_ON_CODE) throw error;
    return { password: false, passkey: false, singleSignOn: true };
  }
  return { ...data.methods, provider: data.sign_in_provider ?? null };
}

const FAILED = Object.freeze({ state: "failed" });

export function createStepUp({
  post = (url, body, config) => axios.post(url, body, config),
  mint = createAssertionMinter(),
  startAuthentication = browserStartAuthentication,
  browserSupportsWebAuthn = browserSupports,
} = {}) {
  // Runs `verify` (the step-up), then exactly one exchange.
  async function run(verify, signal) {
    try {
      if (signal?.aborted) return FAILED;
      await verify();
      if (signal?.aborted) return FAILED;
      const { token } = await mint();
      if (signal?.aborted) return FAILED;
      return typeof token === "string" && token.length > 0
        ? { state: "done", token }
        : FAILED;
    } catch {
      return FAILED;
    }
  }

  return {
    passkeySupported: () => {
      try {
        return Boolean(browserSupportsWebAuthn());
      } catch {
        return false;
      }
    },

    password(password, { signal } = {}) {
      if (typeof password !== "string" || password.length === 0) {
        return Promise.resolve(FAILED);
      }
      return run(
        () => post(STEPUP_PASSWORD_PATH, { password }, { signal }),
        signal,
      );
    },

    passkey({ signal } = {}) {
      return run(async () => {
        const options = (
          await post(STEPUP_PASSKEY_OPTIONS_PATH, {}, { signal })
        )?.data;
        const credential = await startAuthentication({ optionsJSON: options });
        await post(
          STEPUP_PASSKEY_PATH,
          { credential, session_id: options.session_id },
          { signal },
        );
      }, signal);
    },
  };
}
