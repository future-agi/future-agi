import { useEffect } from "react";

// Escape or a click outside the list clears the selection, unless it is closing something on top
// (drawer, editor, confirm) or the user is typing in a field. Returns the click-away handler.
export default function useSelectionDismissal({
  hasSelection,
  overlayOpen,
  clearSelection,
}: {
  hasSelection: boolean;
  overlayOpen: boolean;
  clearSelection: () => void;
}) {
  useEffect(() => {
    if (!hasSelection || overlayOpen) return undefined;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      const el = e.target as HTMLInputElement | null;
      // Typing fields keep Escape; a just-ticked checkbox (which holds focus)
      // or radio does not.
      const typing =
        el?.isContentEditable ||
        ["TEXTAREA", "SELECT"].includes(el?.tagName ?? "") ||
        (el?.tagName === "INPUT" && !["checkbox", "radio"].includes(el.type));
      if (typing) return;
      clearSelection();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [hasSelection, overlayOpen, clearSelection]);

  return (event: MouseEvent | TouchEvent) => {
    if (!hasSelection || overlayOpen) return;
    // The chat uses the checked rows. Cancel can unmount the run dialog before
    // this document listener fires, but the click's original path still includes it.
    const keepSelection = event
      .composedPath()
      .some((node) =>
        (node as Partial<Element>).matches?.(
          "[data-builder-chat], [data-scenario-run-dialog], .MuiPopover-root, .MuiModal-root",
        ),
      );
    if (!keepSelection) clearSelection();
  };
}
