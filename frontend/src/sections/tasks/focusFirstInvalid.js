// After a press of Create with a field missing: scroll to the first invalid
// field, in page order, and put the keyboard focus on it. Reduced motion jumps
// instead of scrolling smoothly.
export function focusFirstInvalid(root = document) {
  const target = [...root.querySelectorAll('[aria-invalid="true"]')].find(
    (el) => !el.disabled,
  );
  if (!target) return false;
  const reduced = Boolean(
    typeof window !== "undefined" &&
      window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches,
  );
  target.scrollIntoView?.({
    block: "center",
    behavior: reduced ? "auto" : "smooth",
  });
  target.focus({ preventScroll: true });
  return true;
}
