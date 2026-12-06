import { paths } from "src/routes/paths";

// The snackbar queue does not survive a full navigation. Carry only a fixed
// notice id to the new document, never the URL, token or response.
const storageKey = "passwordSuccessNotice";
const messages = new Map([
  ["reset", "New password set successfully"],
  ["invite", "Password set successfully. Please log in."],
]);

export function redirectToLoginWithNotice(id, enqueueSnackbar, navigate) {
  try {
    sessionStorage.setItem(storageKey, id);
  } catch {
    // Without storage, keep the in-memory notice and the replay block.
    enqueueSnackbar(messages.get(id), { variant: "success" });
    navigate(paths.auth.jwt.login);
    return;
  }
  window.location.replace(paths.auth.jwt.login);
}

export function consumePasswordSuccessNotice(enqueueSnackbar) {
  const id = sessionStorage.getItem(storageKey);
  if (!id) return;
  sessionStorage.removeItem(storageKey);
  if (messages.has(id)) {
    enqueueSnackbar(messages.get(id), { variant: "success" });
  }
}
