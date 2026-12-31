import { enqueueSnackbar } from "notistack";

const notifyInSnackbar = (text, options) => enqueueSnackbar(text, options);

// Clipboard access is missing on insecure origins (and in jsdom), so a copy
// button must not assume it. Resolves to whether the text was copied.
export async function copyText(
  text,
  message = "Copied to clipboard",
  notify = notifyInSnackbar,
) {
  if (!navigator.clipboard?.writeText) {
    notify("Copying is not available in this browser", {
      variant: "warning",
    });
    return false;
  }
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    notify("Could not copy to clipboard", { variant: "error" });
    return false;
  }
  notify(message, { variant: "success" });
  return true;
}
