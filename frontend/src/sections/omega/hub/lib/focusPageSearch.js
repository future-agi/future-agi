/**
 * Focus the primary search input inside <main> (or document.body) when the
 * user presses the '/' page-search shortcut.
 */
export function focusPageSearch() {
  const main = document.querySelector("main") ?? document.body;
  const candidates = main.querySelectorAll(
    'input[type="search"], input[aria-label*="earch" i], input[placeholder*="earch" i]',
  );
  const el = [...candidates].find((node) => {
    const r = node.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  if (!el) return false;
  el.focus();
  el.select?.();
  return true;
}
