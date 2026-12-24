/** The terminal on the Run tab, for whatever else on the tab leads to it. */
export const TERMINAL_ID = "sandbox-terminal";

/** Brings the terminal into view, and the keyboard with it. */
export function goToTerminal() {
  const terminal = document.getElementById(TERMINAL_ID);
  if (!terminal) return;
  terminal.scrollIntoView?.({ block: "start" });
  terminal.focus({ preventScroll: true });
}
