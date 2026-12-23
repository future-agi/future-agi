// When a key pressed on the page is not a tab shortcut: the Observe tab bar
// and the Insights hub share these guards, so 1, 2, 3, T and A behave the
// same on both.

// Keys typed into a field, an editable element or an open menu's type-ahead
// (MUI menus and listboxes) are not shortcuts.
const TYPE_AHEAD_ROLES = new Set([
  "menu",
  "menuitem",
  "listbox",
  "option",
  "combobox",
  "textbox",
]);
export function typingInto(element) {
  if (!element || typeof element !== "object") return false;
  const tag = element.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (element.isContentEditable) return true;
  const role = element.getAttribute?.("role");
  if (role && TYPE_AHEAD_ROLES.has(role)) return true;
  return Boolean(
    element.closest?.(
      '[role="menu"], [role="listbox"], [contenteditable="true"], [contenteditable=""]',
    ),
  );
}

// A dialog, menu or popover that holds focus (e.g. Save view) owns the keys
// pressed in it: leaving the page would drop what is open there.
const OVERLAY_SELECTOR = [
  '[role="dialog"]',
  '[role="alertdialog"]',
  '[role="menu"]',
  '[role="listbox"]',
  '[aria-modal="true"]',
  ".MuiPopover-root",
  ".MuiModal-root",
].join(", ");
export function insideOverlay(element) {
  if (!element || typeof element !== "object") return false;
  return Boolean(element.closest?.(OVERLAY_SELECTOR));
}
