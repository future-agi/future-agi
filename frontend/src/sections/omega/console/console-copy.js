// The words the Console frame shows while it is not usable. They are passed to
// EmbeddedSurface's `copy` prop, so the gate panel itself stays the shared one.
import { DIAGNOSIS } from "src/sections/omega/embed";
import {
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
} from "src/sections/omega/shared";

import { DEFAULT_CONSOLE_SRC, consoleAddress } from "./console-config";
import { MINT_STATE } from "./session-assertion";

export const CONSOLE_LABEL = "Omega Console";

// Why Future AGI could not mint the Console's key.
const MINT_FAILURE_COPY = {
  [MINT_STATE.SIGNED_OUT]: {
    title: "Your Future AGI session has ended",
    body: "Sign in again, then open Omega Console.",
  },
  [MINT_STATE.REAUTH]: {
    title: "Confirm it's you to open Omega Console",
    body: "You're still signed in to Future AGI. Omega Console also needs a recent check that it's you. Confirm here, or sign in again and you'll come back to this page.",
  },
  [MINT_STATE.REFUSED]: {
    title: "Omega Console isn't available for your role",
    body: "Your role in this workspace doesn't include Omega Console. Ask a workspace admin for access, or switch to another workspace.",
  },
  // Shown only for a moment: a viewer's refusal replaces the frame with the
  // viewer panel (VIEWER_COPY).
  [MINT_STATE.VIEWER]: {
    title: "Viewers can't use Omega Console",
    body: "Ask a workspace owner or admin for member access, or switch to another workspace.",
  },
  [MINT_STATE.OPERATOR]: {
    title: "Operators can't use Omega Console",
    body: "Ask a workspace owner or admin for member access, or switch to another workspace.",
  },
  [MINT_STATE.NO_WORKSPACE]: {
    title: "No workspace access",
    body: "You don't have access to a workspace in this organization yet. Ask an organization owner or admin to add you to a workspace.",
  },
  [MINT_STATE.UNAVAILABLE]: {
    title: "Omega Console can't sign you in right now",
    body: "Future AGI couldn't start an Omega Console session. Try again in a moment.",
  },
};

// The exchange wants a recent check that it's this person. What they can do
// about it depends on their session (use-console-reauth.jsx): `title` and `body`
// before the Console opens, `notice` above one that is open. `other` is the
// second button. A social session's first button names its provider, so its
// words here have no `action`.
export const REAUTH_COPY = Object.freeze({
  prompt: {
    ...MINT_FAILURE_COPY[MINT_STATE.REAUTH],
    notice:
      "Confirm it's you to keep using Omega Console. What you typed stays here.",
    action: "Confirm it's you",
    other: "Sign in again",
  },
  social: {
    title: "Sign in again to open Omega Console",
    body: "You're still signed in to Future AGI. Omega Console also needs a recent sign-in. Sign in again and you'll come back to this page.",
    notice:
      "Omega Console needs a recent sign-in. Signing in again leaves this page and brings you back, so copy what you typed first.",
    other: "Confirm another way",
  },
  "add-method": {
    title: "Sign in again to open Omega Console",
    body: "You're still signed in to Future AGI. Omega Console also needs a recent sign-in. Sign in again and you'll come back to this page. To confirm without leaving it next time, add a passkey in your profile settings.",
    notice:
      "Omega Console needs a recent sign-in. Signing in again leaves this page and brings you back, so copy what you typed first.",
    action: "Sign in again",
    other: "Open profile settings",
  },
  organization: {
    title: "Your organization's sign-in can't open Omega Console",
    body: "You're signed in to Future AGI through your organization. Omega Console opens only after a sign-in with your own Future AGI password or passkey. If you have one, sign in with it and you'll come back here. Without one, Omega Console can't open for you yet.",
    notice:
      "Omega Console needs a sign-in with your own Future AGI password or passkey. Signing in leaves this page, so copy what you typed first.",
    action: "Sign in another way",
  },
  support: {
    title: "A support session can't open Omega Console",
    body: "Future AGI support started this session. Omega Console opens only for a person who signed in themselves.",
    notice:
      "A support session can't use Omega Console. Signing in leaves this page, so copy what you typed first.",
    action: "Sign in as yourself",
  },
});

export const REAUTH_PROMPT = Object.freeze({
  title: "Confirm it's you to use Omega Console",
  failed:
    "We couldn't confirm it's you. Try again. After several tries, wait ten minutes first.",
});

export const SIGN_IN_LABEL = "Sign in";

// The frame asked for a key and none came, without a known reason.
const NEEDS_KEY_COPY = {
  title: "Omega Console needs to reconnect",
  body: "Your Omega Console session didn't start. Reconnect to try again.",
};

// The Console turned the key down (it expired or was already used).
const REFUSED_COPY = {
  title: "Your Omega Console session ended",
  body: "Omega Console didn't accept this session. Reconnect to start a new one.",
};

// No hello in time. Browser-specific causes keep the shared wording; they
// only apply when the Console is pointed at a server on this computer.
const BROWSER_CAUSES = new Set([
  DIAGNOSIS.localNetworkDenied,
  DIAGNOSIS.localNetworkPrompt,
  DIAGNOSIS.safari,
  DIAGNOSIS.brave,
]);

// Every other cause: nothing at the frame's address said hello in time, and
// the address did not answer like a Console either (console-answer.js). A
// deployment that does not route that address to the Console (a 404, often
// one that refuses to be framed) looks the same from here as a Console that
// is down, so the words claim neither. An admin gets the address and
// what to check there; anyone else is asked to tell their admin.
const UNREACHABLE_TITLE = "Omega Console isn't reachable from this deployment";

const UNREACHABLE_MEMBER_BODY =
  "Ask your workspace admin to check the Omega Console service.";

const unreachableAdminBody = ({ address, crossOrigin }) =>
  crossOrigin
    ? `Omega Console didn't answer at ${address}. If you run this deployment, check that the Omega Console service there is healthy and lets this site show it in a frame. Then try again.`
    : `Omega Console didn't answer at ${address}. If you run this deployment, route ${address} to the Omega Console service, or check that the service is healthy. Then try again.`;

const unreachableCopy = (where, admin) => ({
  title: UNREACHABLE_TITLE,
  body: admin ? unreachableAdminBody(where) : UNREACHABLE_MEMBER_BODY,
});

// The Console is there, and still did not load in all that time.
const TOO_SLOW_COPY = {
  title: "Omega Console is taking too long to load",
  body: "Your connection may be slow, or part of the Console didn't arrive. Try again.",
};

const OPENING_CONSOLE = "Opening Omega Console…";

// The opening panel once it takes long: nothing is wrong yet.
const SLOW_COPY = {
  note: "This is taking longer than usual.",
  retry: "Try again",
};

const diagnosisCopy = (where, admin) => (cause) => {
  if (BROWSER_CAUSES.has(cause)) return undefined;
  if (cause === DIAGNOSIS.tooSlow) return TOO_SLOW_COPY;
  return unreachableCopy(where, admin);
};

/**
 * @param {string | null} mintFailure  a MINT_STATE value, or null
 * @param {{ src?: string, admin?: boolean }} [options]  `src`: the frame's
 *   Console URL, which the no-answer panel names for an admin (defaults to
 *   DEFAULT_CONSOLE_SRC). `admin`: the viewer is a workspace or organization
 *   admin; anyone else, or a role not known yet, gets the member line.
 */
export function consoleGateCopy(
  mintFailure,
  { src = DEFAULT_CONSOLE_SRC, admin = false } = {},
) {
  return {
    connecting: OPENING_CONSOLE,
    slow: SLOW_COPY,
    needsKey: MINT_FAILURE_COPY[mintFailure] || NEEDS_KEY_COPY,
    refused: REFUSED_COPY,
    diagnosis: diagnosisCopy(consoleAddress(src), admin === true),
  };
}

// The words shown on the gate panel while a sign-in proxy session for this
// site has expired. Built strictly from the shared sign-in constants so every
// Omega surface uses the same wording.
export const CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID =
  "omega-console-sign-in-expired-reload";

const SIGN_IN_EXPIRED_PANEL = Object.freeze({
  title: SIGN_IN_EXPIRED_TITLE,
  body: SIGN_IN_EXPIRED_DESCRIPTION,
});

/**
 * Gate panel copy while a sign-in proxy session has expired: replaces every
 * gate message (including browser causes) and button with the shared sign-in
 * wording and a reload action, keeps the opening spinner label, and omits
 * `slow` so the waiting note stays in place.
 *
 * @param {{ onReload?: () => void }} [options]
 */
export function consoleExpiredSignInCopy({ onReload } = {}) {
  const reloadAction = {
    label: SIGN_IN_EXPIRED_ACTION,
    onClick: onReload,
    testId: CONSOLE_SIGN_IN_EXPIRED_RELOAD_TEST_ID,
  };
  return {
    connecting: OPENING_CONSOLE,
    checking: OPENING_CONSOLE,
    waitingNote: SIGN_IN_EXPIRED_TITLE,
    needsKey: SIGN_IN_EXPIRED_PANEL,
    refused: SIGN_IN_EXPIRED_PANEL,
    diagnosis: () => SIGN_IN_EXPIRED_PANEL,
    action: () => reloadAction,
  };
}

// A viewer (CP P10, D6): no frame, one way to check again after a role change.
export const VIEWER_COPY = Object.freeze({
  title: "Viewers can't use Omega Console",
  body: "Your role in this workspace is Viewer. Ask a workspace owner or admin for member access, or switch to another workspace.",
  check: "Check again",
  checking: "Checking…",
  still: "You're still a viewer in this workspace.",
  failed:
    "Future AGI couldn't check your access just now. Try again in a moment.",
});

// An operator, by the organization or the workspace role.
export const OPERATOR_COPY = Object.freeze({
  title: "Operators can't use Omega Console",
  body: "Your role in this workspace is Operator. Ask a workspace owner or admin for member access, or switch to another workspace.",
  check: "Check again",
  checking: "Checking…",
  still: "Your role in this workspace is still Operator.",
  failed:
    "Future AGI couldn't check your access just now. Try again in a moment.",
});

// An invited member with no workspace seat (403 workspace_required).
export const NO_WORKSPACE_COPY = Object.freeze({
  title: "No workspace access",
  body: "You don't have access to a workspace in this organization yet. Ask an organization owner or admin to add you to a workspace.",
  check: "Check again",
  checking: "Checking…",
  still: "You still don't have access to a workspace in this organization.",
  failed:
    "Future AGI couldn't check your access just now. Try again in a moment.",
});
