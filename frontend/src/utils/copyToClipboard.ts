import { logger } from "./logger";

const DIALOG_HOST_SELECTOR =
  '[role="dialog"], [aria-modal="true"], .MuiDialog-container';
const OPEN_DIALOG_SELECTOR =
  '[role="dialog"][aria-modal="true"], .MuiDialog-container';

function resolveFallbackContainer(previousFocus: Element | null): HTMLElement {
  const directHost = previousFocus?.closest?.(DIALOG_HOST_SELECTOR);
  if (directHost instanceof HTMLElement) return directHost;

  const modalRoot = previousFocus?.closest?.(".MuiModal-root");
  const modalHost = modalRoot?.querySelector?.(DIALOG_HOST_SELECTOR);
  if (modalHost instanceof HTMLElement) return modalHost;

  if (!previousFocus || previousFocus === document.body) {
    const openDialogs = document.querySelectorAll(OPEN_DIALOG_SELECTOR);
    const topDialog = openDialogs[openDialogs.length - 1];
    if (topDialog instanceof HTMLElement) return topDialog;
  }

  return document.body;
}

export async function copyToClipboard(text: unknown): Promise<boolean> {
  // Serialize objects/arrays to JSON to avoid "[object Object]" from .toString();
  // pass primitives through unchanged.
  const value =
    typeof text === "object" && text !== null
      ? JSON.stringify(text, null, 2)
      : text;
  try {
    // navigator.clipboard is undefined on insecure (http) origins; guard with
    // optional chaining before touching .writeText so it never throws
    // "Cannot read properties of undefined (reading 'writeText')".
    if (navigator?.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(value as string);
        return true;
      } catch (clipboardErr) {
        logger.warn("Clipboard API write failed: ", clipboardErr);
      }
    }
    // Fallback for contexts without the async Clipboard API (e.g. plain HTTP).
    if (typeof document.execCommand !== "function") {
      return false;
    }
    const textValue = value == null ? "" : String(value);
    const textarea = document.createElement("textarea");
    textarea.value = textValue;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.top = "-9999px";
    textarea.style.left = "-9999px";
    textarea.style.opacity = "0";
    // Copying from the textarea takes focus from the control that asked for
    // the copy. Mount inside any active dialog focus trap so the trap does not
    // steal focus before execCommand("copy") runs, then restore focus after.
    const previousFocus = document.activeElement as HTMLElement | null;
    const host = resolveFallbackContainer(previousFocus);
    host.appendChild(textarea);
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, textValue.length);
    let ok = false;
    try {
      const hasFocusAndSelection =
        document.activeElement === textarea &&
        (textValue.length === 0 ||
          textarea.selectionEnd > textarea.selectionStart);
      if (hasFocusAndSelection) {
        ok = Boolean(document.execCommand("copy"));
      }
    } finally {
      textarea.remove();
      if (previousFocus && previousFocus !== document.body) {
        previousFocus.focus?.({ preventScroll: true });
      }
    }
    return ok;
  } catch (err) {
    // Expected on non-secure contexts / when clipboard is blocked.
    // Log as a warning (breadcrumb) rather than an error (Sentry issue).
    logger.warn("Failed to copy text: ", err);
    return false;
  }
}
