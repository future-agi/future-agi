/**
 * Whether ↑/↓ pressed now may step a drawer to its previous or next item.
 *
 * The keys belong to whatever is on top: a menu, dialog or second drawer opened
 * over the item. Stepping behind it would swap the item under a half-filled
 * form (labels, tags, a dataset) and drop what was entered.
 *
 * @param {KeyboardEvent} event
 * @param {?Element} drawerElement any element inside the drawer that steps
 */
export function takesArrowStep(event, drawerElement) {
  // A menu, select or slider already moved with this key.
  if (event.defaultPrevented) return false;
  const { target } = event;
  if (
    target?.tagName === "INPUT" ||
    target?.tagName === "TEXTAREA" ||
    target?.isContentEditable
  )
    return false;
  const layer = target?.closest?.(".MuiModal-root");
  return !layer || layer.contains(drawerElement ?? null);
}
