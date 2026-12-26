import { enqueueSnackbar } from "notistack";

// One rule for where a connector outcome is said. While an app's drawer is
// open, the drawer says it inline, in its own words, and no toast repeats it
// over the drawer (on a phone the drawer fills the screen, so a toast would
// sit on its content). With no drawer open, the outcome is a toast.
//
// The open drawer registers where it says things (sayInDrawer); every
// connector outcome goes through notify(), which uses it when there is one.
let drawerSink = null;

// Registers `say({ message, variant, kind })` as the open drawer's inline notice
// for as long as the drawer shows; returns the function that unregisters it.
export function sayInDrawer(say) {
  drawerSink = say;
  return () => {
    if (drawerSink === say) drawerSink = null;
  };
}

// Says `message` once: inline in the open drawer, or as a toast. `kind`
// names the outcome, so the drawer can leave out one it already shows.
export function notify(message, { variant = "default", kind } = {}) {
  if (!message) return;
  if (drawerSink) {
    drawerSink({ message, variant, kind });
    return;
  }
  enqueueSnackbar(message, { variant });
}

// The Alert severity a notice variant is shown with.
export function noticeSeverity(variant) {
  return ["success", "info", "warning", "error"].includes(variant)
    ? variant
    : "info";
}

// A done or a plain fact is announced politely (status); a warning or an
// error interrupts (alert).
export function noticeRole(variant) {
  return variant === "warning" || variant === "error" ? "alert" : "status";
}

export function noticePresentation(variant) {
  return { severity: noticeSeverity(variant), role: noticeRole(variant) };
}
