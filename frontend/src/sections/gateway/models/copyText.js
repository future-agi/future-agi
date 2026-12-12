import { enqueueSnackbar } from "notistack";

const notifyInSnackbar = (text, options) => enqueueSnackbar(text, options);

// Clipboard access is missing on insecure origins (and in jsdom), so a copy
// button must not assume it.
export function copyText(
  text,
  message = "Copied to clipboard",
  notify = notifyInSnackbar,
) {
  if (!navigator.clipboard?.writeText) {
    notify("Copying is not available in this browser", {
      variant: "warning",
    });
    return;
  }
  navigator.clipboard
    .writeText(text)
    .then(() => notify(message, { variant: "success" }))
    .catch(() => notify("Could not copy to clipboard", { variant: "error" }));
}
