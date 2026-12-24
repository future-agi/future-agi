/** The terminal on the Run tab, for whatever else on the tab leads to it. */
export const TERMINAL_ID = "sandbox-terminal";

/** Where its commands are typed. */
export const TERMINAL_FIELD_ID = "sandbox-terminal-field";

/** Brings the terminal into view, and the keyboard with it. */
export function goToTerminal() {
  const terminal = document.getElementById(TERMINAL_ID);
  if (!terminal) return;
  terminal.scrollIntoView?.({ block: "start" });
  const field = document.getElementById(TERMINAL_FIELD_ID);
  (field && !field.disabled ? field : terminal).focus({ preventScroll: true });
}
