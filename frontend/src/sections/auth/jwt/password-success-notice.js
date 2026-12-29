import { paths } from "src/routes/paths";

// The snackbar queue does not survive a full navigation. Carry only a fixed
// notice id and the time it was set to the new document, never the URL, token
// or response.
const storageKey = "passwordSuccessNotice";
// A notice belongs to the login page load that follows the redirect; one left
// behind (for example when a signed-in user is sent on to the dashboard) must
// not show up on a later visit.
export const NOTICE_MAX_AGE_MS = 30_000;
const messages = new Map([
  ["reset", "New password set successfully"],
  ["invite", "Password set successfully. Please log in."],
  // Where sign-up stays open, the server answers a new address and a known one
  // alike. This is true for both and does not tell which one it was.
  [
    "signup",
    "If this address is new, your account is ready. Sign in with the password you chose. If you already had an account or an invitation, use that.",
  ],
]);

const show = (id, enqueueSnackbar) =>
  enqueueSnackbar(messages.get(id), {
    variant: id === "signup" ? "info" : "success",
  });

// Leaves the notice for the login page, or shows it here when there is no
// storage. Returns whether it was left.
export function leaveNoticeForLogin(id, enqueueSnackbar) {
  try {
    sessionStorage.setItem(storageKey, JSON.stringify({ id, at: Date.now() }));
    return true;
  } catch {
    show(id, enqueueSnackbar);
    return false;
  }
}

export function redirectToLoginWithNotice(id, enqueueSnackbar, navigate) {
  if (!leaveNoticeForLogin(id, enqueueSnackbar)) {
    // Without storage, keep the in-memory notice and the replay block.
    // Replace, so Back does not return to the used link.
    navigate(paths.auth.jwt.login, { replace: true });
    return;
  }
  window.location.replace(paths.auth.jwt.login);
}

export function consumePasswordSuccessNotice(enqueueSnackbar) {
  const stored = sessionStorage.getItem(storageKey);
  if (!stored) return;
  sessionStorage.removeItem(storageKey);
  let notice;
  try {
    notice = JSON.parse(stored);
  } catch {
    return;
  }
  const age = Date.now() - Number(notice?.at);
  if (!(age >= 0 && age <= NOTICE_MAX_AGE_MS)) return;
  if (messages.has(notice?.id)) show(notice.id, enqueueSnackbar);
}
