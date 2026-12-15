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
]);

export function redirectToLoginWithNotice(id, enqueueSnackbar, navigate) {
  try {
    sessionStorage.setItem(storageKey, JSON.stringify({ id, at: Date.now() }));
  } catch {
    // Without storage, keep the in-memory notice and the replay block.
    enqueueSnackbar(messages.get(id), { variant: "success" });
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
  if (messages.has(notice?.id)) {
    enqueueSnackbar(messages.get(notice.id), { variant: "success" });
  }
}
