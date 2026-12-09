// A workspace switch reloads the whole page. Before it does, the switcher
// leaves a short-lived note in this tab so the reloaded switcher can take
// focus back, instead of leaving the person on the page body.

import { workspaceSwitchTarget } from "src/contexts/workspaceSwitchTarget";

// Where the reload after a switch lands: the home of the product the person
// is in (a Gateway page stays in the Gateway), Future AGI's usual landing
// otherwise. One mapping, shared with switchWorkspace's own fallback.
export function workspaceSwitchLanding(pathname) {
  return workspaceSwitchTarget(pathname);
}

const KEY = "workspace-switch-return-focus";
const MAX_AGE_MS = 30000;

export function markWorkspaceSwitchFocus() {
  try {
    sessionStorage.setItem(KEY, String(Date.now()));
  } catch {
    // Storage unavailable: focus falls back to the browser default.
  }
}

export function clearWorkspaceSwitchFocus() {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // ignore
  }
}

// True once, right after a switch; the note is removed when read.
export function takeWorkspaceSwitchFocus() {
  let stamp = null;
  try {
    stamp = sessionStorage.getItem(KEY);
    sessionStorage.removeItem(KEY);
  } catch {
    return false;
  }
  const at = Number(stamp);
  return Boolean(stamp) && Date.now() - at >= 0 && Date.now() - at < MAX_AGE_MS;
}
