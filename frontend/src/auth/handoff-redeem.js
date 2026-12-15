import { HOST_API } from "src/config-global";
import { paths } from "src/routes/paths";
import { safeInAppPath } from "src/utils/safeInAppPath";

import {
  bootstrapSamlSession,
  isSafeSamlNext,
  replaceBrowserSession,
} from "./saml-bootstrap";

// After Google, GitHub, Microsoft, AWS Marketplace or SAML sign-in the app
// opens with #handoff=<one-time code>&kind=<sso|aws_marketplace|saml> (plus
// next, is_new_user and auth).
// index.html takes those values out of the address bar before any other
// script runs and holds them in window.__authHandoff, which returns them once.
// The code is good for one exchange within 60 seconds, from this browser only:
// the sign-in redirect set a binder cookie on the API host, which the exchange
// sends back (accounts/views/handoff_exchange.py).

export const HANDOFF_CODE = /^[A-Za-z0-9_-]{43}$/;
export const HANDOFF_KINDS = new Set(["sso", "aws_marketplace", "saml"]);
export const HANDOFF_DENIED_PATH = `${paths.auth.jwt.login}?denied=true`;
const REDEEM_TIMEOUT_MS = 15000;

function takeHeldHandoff() {
  try {
    const held = window.__authHandoff;
    return held && typeof held === "object" ? held : null;
  } catch {
    return null;
  }
}

// The session tokens for a code, or null when the server does not return them.
async function exchangeHandoff(code, kind) {
  const base = HOST_API.replace(/\/+$/, "");
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), REDEEM_TIMEOUT_MS);
  try {
    const response = await fetch(`${base}/accounts/handoff/redeem/`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code, kind }),
      // The binder cookie lives on the API host, which may be another origin.
      credentials: "include",
      cache: "no-store",
      redirect: "error",
      // The page's no-referrer policy would send `Origin: null` on a
      // same-origin POST; the server matches Origin against the app's address.
      referrerPolicy: "strict-origin",
      signal: controller.signal,
    });
    if (!response.ok) return null;
    const body = await response.json();
    if (typeof body?.access !== "string" || !body.access) return null;
    return {
      access: body.access,
      refresh:
        typeof body.refresh === "string" && body.refresh ? body.refresh : null,
    };
  } catch {
    return null;
  } finally {
    clearTimeout(timeout);
  }
}

function currentPath() {
  return (
    window.location.pathname + window.location.search + window.location.hash
  );
}

// Google, GitHub, Microsoft and AWS Marketplace: the stored return path (set before sign-in)
// wins, then a safe `next`; otherwise the landing page itself.
function startSsoSession(tokens, held) {
  const returnTo =
    safeInAppPath(localStorage.getItem("redirectUrl")) ||
    (isSafeSamlNext(held.next) ? safeInAppPath(held.next) : null);

  replaceBrowserSession(tokens.access);
  if (tokens.refresh) {
    localStorage.setItem("refreshToken", tokens.refresh);
  } else {
    localStorage.removeItem("refreshToken");
  }
  localStorage.removeItem("redirectUrl");
  if (held.isNewUser === "true") {
    localStorage.setItem("isNewOAuthSignup", "1");
    localStorage.setItem("isNewOAuthSignupAt", String(Date.now()));
  }
  if (returnTo) {
    localStorage.setItem("initial-render", "done");
    return returnTo;
  }
  return window.location.pathname;
}

// SAML: the auth guard opens a safe `next` once the session is ready.
function startSamlSession(tokens, held) {
  bootstrapSamlSession({ accessToken: tokens.access, next: held.next });
  return currentPath();
}

/**
 * Exchanges the sign-in handoff that index.html held for the session tokens.
 * Resolves to "none" when there is no handoff, "redeemed" once the tokens are
 * stored, and "denied" when the code is malformed or the server does not
 * accept it; the browser then opens the login page with ?denied=true ("failed"
 * if that navigation could not start).
 *
 * At startup (main.jsx, before the first render) the landing address is set
 * in place. With `reload`, for a handoff that arrives on an open page, the
 * destination opens as a new document so every provider starts afresh.
 */
export async function redeemAuthHandoff({ reload = false } = {}) {
  const held = takeHeldHandoff();
  if (!held) return "none";

  const { code, kind } = held;
  const valid =
    typeof code === "string" &&
    HANDOFF_CODE.test(code) &&
    HANDOFF_KINDS.has(kind);
  const tokens = valid ? await exchangeHandoff(code, kind) : null;

  if (!tokens) {
    try {
      window.location.replace(HANDOFF_DENIED_PATH);
      return "denied";
    } catch {
      // Without that navigation the app starts, and the auth guard opens the
      // login page for a visitor without a session.
      return "failed";
    }
  }

  const target =
    kind === "saml"
      ? startSamlSession(tokens, held)
      : startSsoSession(tokens, held);

  if (reload) {
    window.location.replace(target);
  } else if (target !== currentPath()) {
    window.history.replaceState(window.history.state, "", target);
  }
  return "redeemed";
}
