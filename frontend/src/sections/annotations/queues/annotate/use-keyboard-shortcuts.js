import { useEffect } from "react";
// Focus guards live in utils/keyboard-guards.js (one keymap, PRODUCT-SPEC §4.1).
import { isSafeForSingleKey, isTextInput } from "src/utils/keyboard-guards";

const isEditableTextTarget = (target) => {
  if (!target || typeof target !== "object") return false;
  if (typeof target.isContentEditable === "boolean") {
    if (target.isContentEditable) return true;
  } else if (
    target.closest?.(
      '[contenteditable=""], [contenteditable="true"], [contenteditable="plaintext-only"]',
    )
  ) {
    return true;
  }
  const tag = target.tagName?.toLowerCase();
  if (tag === "textarea") return true;
  if (tag === "input") {
    const type = String(target.type || "text").toLowerCase();
    return type !== "range" && type !== "hidden" && isTextInput(target);
  }
  return false;
};

const isSubmitShortcut = (e) =>
  (e.ctrlKey || e.metaKey) &&
  !e.altKey &&
  (e.key === "Enter" ||
    (!e.shiftKey && typeof e.key === "string" && e.key.toLowerCase() === "s"));

/**
 * iterate r3 G3 merge: ↓ / ↑ are next / previous on every keymap surface,
 * review included (the `?` sheet shows J / ↓), so they move items here too;
 * they stay with a widget that handled them already (a tree) or uses them
 * itself (a radio group, listbox, menu, tree or grid).
 */
const ownsVerticalArrows = (e, focused) =>
  e.defaultPrevented ||
  (focused?.tagName === "INPUT" && focused.type === "radio") ||
  !!focused?.closest?.(
    '[role="radiogroup"], [role="tree"], [role="treegrid"], [role="grid"], [role="listbox"], [role="menu"]',
  );

/**
 * Review workspace keys (§4.1): ⌘↵ / ⌘S submit, S skip, ←/→, ↑/↓ and K/J
 * previous / next, Esc exit, ? the shortcut sheet. Single keys only fire
 * from safe contexts (never while typing).
 */
export default function useKeyboardShortcuts({
  onSubmit,
  onSkip,
  onPrev,
  onNext,
  onEscape,
  onHelp,
  canPrev = true,
  canNext = true,
}) {
  useEffect(() => {
    const captureHandler = (e) => {
      if (e.defaultPrevented || !isSubmitShortcut(e)) return;
      // Let editable text inputs handle Ctrl/Cmd+Enter first (for example,
      // discussion comment boxes that send on Cmd/Ctrl+Enter); unhandled text
      // field chords still submit in the bubble handler below.
      if (e.key === "Enter" && isEditableTextTarget(e.target)) return;
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      onSubmit?.();
    };

    const handler = (e) => {
      const focused = document.activeElement;

      // Ctrl/Cmd+Enter or Ctrl/Cmd+S -> Submit (fallback for editable text
      // fields that did not consume Ctrl/Cmd+Enter themselves).
      if (isSubmitShortcut(e)) {
        if (e.defaultPrevented) return;
        e.preventDefault();
        onSubmit?.();
        return;
      }
      if (e.ctrlKey || e.metaKey || e.altKey) return;

      // Remaining single-key shortcuts only fire from safe contexts
      if (!isSafeForSingleKey(focused)) return;

      switch (e.key) {
        case "s":
        case "S":
          e.preventDefault();
          onSkip?.();
          break;
        case "ArrowLeft":
        case "k":
        case "K":
          // Suppress native arrow scroll even at the boundary; only gate the nav.
          e.preventDefault();
          if (canPrev) onPrev?.();
          break;
        case "ArrowRight":
        case "j":
        case "J":
          e.preventDefault();
          if (canNext) onNext?.();
          break;
        case "ArrowUp":
        case "ArrowDown":
          if (ownsVerticalArrows(e, focused)) break;
          // Like ← / →: no native scroll, even at the boundary.
          e.preventDefault();
          if (e.key === "ArrowUp") {
            if (canPrev) onPrev?.();
          } else if (canNext) onNext?.();
          break;
        case "?":
          if (!onHelp) break;
          e.preventDefault();
          onHelp();
          break;
        case "Escape":
          if (!onEscape) break;
          e.preventDefault();
          onEscape();
          break;
        default:
          break;
      }
    };

    document.addEventListener("keydown", captureHandler, true);
    document.addEventListener("keydown", handler);
    return () => {
      document.removeEventListener("keydown", captureHandler, true);
      document.removeEventListener("keydown", handler);
    };
  }, [onSubmit, onSkip, onPrev, onNext, onEscape, onHelp, canPrev, canNext]);
}
