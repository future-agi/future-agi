// Keyboard movement in a tab bar whose tabs share one tab stop (tabIndex 0 on
// one tab, -1 on the others). The bar that puts role="tablist" around the tabs
// must handle these keys too, or the other tabs can't be reached.

const NAV_KEYS = ["ArrowLeft", "ArrowRight", "Home", "End"];

/**
 * onKeyDown for the role="tablist" element: the arrows, Home and End move
 * focus between its tabs (Enter or Space opens the focused one).
 */
export function handleTabListKeyDown(event) {
  if (!NAV_KEYS.includes(event.key)) return;
  // Alt+Left is the browser's Back.
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  // Only from a tab: a rename field and a drag handle use the arrows too.
  if (event.target.getAttribute("role") !== "tab") return;
  const tabs = [...event.currentTarget.querySelectorAll('[role="tab"]')];
  const index = tabs.indexOf(event.target);
  const next =
    event.key === "Home"
      ? 0
      : event.key === "End"
        ? tabs.length - 1
        : (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) %
          tabs.length;
  event.preventDefault();
  tabs[next]?.focus();
}
