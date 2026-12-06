import axiosInstance, { endpoints } from "src/utils/axios";
import { SS_KEY_PENDING_INVITE_ACCEPT } from "src/utils/sessionKeys";

// An active account's emailed invite link is accepted only under a full
// sign-in of that account. The link's page keeps what the accept needs in
// this tab's sessionStorage, under one key, until that sign-in completes.
// A password sign-in sends it with the credentials, so the server accepts it
// before deciding which organization the session opens in; a sign-in with a
// second step or a passkey sends it once signed in. The token is never put
// in a route, query string, navigation state, log or analytics event.
// Logging out, or signing in through an identity provider, clears it: the
// link, opened again in that signed-in session, accepts.

export const PENDING_INVITE_ACCEPT_KEY = SS_KEY_PENDING_INVITE_ACCEPT;

// The code the link's page gets for an account that is active already.
export const SIGN_IN_REQUIRED_CODE = "sign_in_required";

export const INVITE_SIGN_IN_NOTICE = "Sign in to accept this invitation.";
export const INVITE_ACCEPT_REFUSED = "This invitation cannot be accepted.";
export const INVITE_ACCEPT_FAILED =
  "The invitation could not be accepted. Open the invitation link again.";

export const isSignInRequired = (error) =>
  error?.statusCode === 403 && error?.code === SIGN_IN_REQUIRED_CODE;

export const storePendingInviteAccept = (uuid, token) => {
  if (!uuid || !token) return;
  try {
    sessionStorage.setItem(
      PENDING_INVITE_ACCEPT_KEY,
      JSON.stringify({ uuid, token }),
    );
  } catch {
    // Storage unavailable: the link can be opened again after signing in.
  }
};

export const clearPendingInviteAccept = () => {
  try {
    sessionStorage.removeItem(PENDING_INVITE_ACCEPT_KEY);
  } catch {
    // Storage unavailable: nothing was kept.
  }
};

export const hasPendingInviteAccept = () => {
  try {
    return sessionStorage.getItem(PENDING_INVITE_ACCEPT_KEY) !== null;
  } catch {
    return false;
  }
};

const readToken = (raw) => {
  if (!raw) return null;
  try {
    const { token } = JSON.parse(raw) || {};
    return typeof token === "string" && token ? token : null;
  } catch {
    return null;
  }
};

// Read and removed in one step, so a stored accept is sent at most once.
const takePendingInviteToken = () => {
  let raw = null;
  try {
    raw = sessionStorage.getItem(PENDING_INVITE_ACCEPT_KEY);
    sessionStorage.removeItem(PENDING_INVITE_ACCEPT_KEY);
  } catch {
    return null;
  }
  return readToken(raw);
};

/**
 * The kept token, read without removing it, for a password sign-in to send
 * with the credentials. The sign-in's answer settles it
 * (settleInviteSentWithSignIn); one that asks for a second step leaves it
 * kept for after that step.
 */
export const keptInviteToken = () => {
  try {
    return readToken(sessionStorage.getItem(PENDING_INVITE_ACCEPT_KEY));
  } catch {
    return null;
  }
};

const joinedMessage = (response) => {
  const body = response?.data;
  const orgName = body?.result?.org_name ?? body?.org_name;
  return typeof orgName === "string" && orgName
    ? `You have joined ${orgName}.`
    : "You have joined the organization.";
};

/**
 * After a password sign-in that sent the kept token and was answered with a
 * session: the server accepted it when the answer names the organization,
 * and refused it otherwise. The kept token is cleared either way and the
 * person told. Returns "joined" or "refused".
 */
export function settleInviteSentWithSignIn(response, enqueueSnackbar) {
  clearPendingInviteAccept();
  const orgName = response?.data?.org_name;
  if (typeof orgName === "string" && orgName) {
    enqueueSnackbar?.(joinedMessage(response), { variant: "success" });
    return "joined";
  }
  enqueueSnackbar?.(INVITE_ACCEPT_REFUSED, { variant: "error" });
  return "refused";
}

/**
 * Sends the stored accept, if there is one, under the session a normal
 * sign-in has just stored, and clears it whatever the answer. Never throws,
 * so the caller's sign-in and its navigation go on as usual.
 *
 * Returns "joined", "refused" or "failed", or null when nothing was stored.
 */
export async function acceptPendingInvite(enqueueSnackbar) {
  const token = takePendingInviteToken();
  if (!token) return null;
  try {
    const response = await axiosInstance.post(
      endpoints.invite.acceptWithToken(),
      { token },
    );
    enqueueSnackbar?.(joinedMessage(response), { variant: "success" });
    return "joined";
  } catch (error) {
    if (error?.statusCode === 400) {
      enqueueSnackbar?.(INVITE_ACCEPT_REFUSED, { variant: "error" });
      return "refused";
    }
    enqueueSnackbar?.(INVITE_ACCEPT_FAILED, { variant: "error" });
    return "failed";
  }
}
