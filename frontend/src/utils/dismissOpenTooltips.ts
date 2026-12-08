/**
 * Dismisses any open MUI Tooltip poppers cleanly without firing Escape
 * (which could accidentally close modals/drawers on the destination route).
 *
 * MUI Tooltips link their trigger element to the open `[role="tooltip"]` popper
 * via `aria-labelledby` or `aria-describedby` and close on `mouseleave` / `blur`.
 */
const EDITABLE_TAGS = new Set(["INPUT", "TEXTAREA", "SELECT"]);

function isEditable(el: Element | null): boolean {
  if (!el) return false;
  if (EDITABLE_TAGS.has(el.tagName)) return true;
  return Boolean((el as HTMLElement).isContentEditable);
}

export function dismissOpenTooltips(root: Document = document): void {
  if (typeof root === "undefined" || !root) return;

  const tooltips = root.querySelectorAll('[role="tooltip"]');
  tooltips.forEach((tip) => {
    const id = tip.getAttribute("id");
    if (!id) return;
    const escaped =
      typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? CSS.escape(id)
        : id.replace(/([^\w-])/g, "\\$1");
    const triggers = root.querySelectorAll(
      `[aria-labelledby~="${escaped}"], [aria-describedby~="${escaped}"]`,
    );
    triggers.forEach((trigger) => {
      trigger.dispatchEvent(new MouseEvent("mouseleave", { bubbles: false }));
      trigger.dispatchEvent(new MouseEvent("mouseout", { bubbles: true }));
      if (trigger instanceof HTMLElement && !isEditable(trigger)) {
        trigger.blur();
      }
    });
  });

  const active = root.activeElement;
  if (
    active instanceof HTMLElement &&
    active !== root.body &&
    !isEditable(active) &&
    (active.hasAttribute("aria-labelledby") ||
      active.hasAttribute("aria-describedby") ||
      active.tagName === "A" ||
      active.tagName === "BUTTON")
  ) {
    // Only blur when a tooltip was actually open or on explicit cleanup; avoid
    // stealing focus when no tooltip is open and caller didn't ask for blur.
    if (tooltips.length > 0) {
      active.blur();
    }
  }
}
