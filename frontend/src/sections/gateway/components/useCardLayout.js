import { useEffect, useState } from "react";

// Below 640px a table gives way to stacked cards (shell contract section 5).
export const CARD_QUERY = "(max-width:639.95px)";

// Whether the window is narrower than 640px. Reads matchMedia defensively
// (a test or an old browser may lack it) and follows changes.
export default function useCardLayout() {
  const read = () => {
    if (typeof window === "undefined" || !window.matchMedia) return false;
    return Boolean(window.matchMedia(CARD_QUERY)?.matches);
  };
  const [cards, setCards] = useState(read);
  useEffect(() => {
    const list =
      typeof window !== "undefined" && window.matchMedia
        ? window.matchMedia(CARD_QUERY)
        : null;
    if (!list) return undefined;
    const onChange = () => setCards(Boolean(list.matches));
    onChange();
    list.addEventListener?.("change", onChange);
    return () => list.removeEventListener?.("change", onChange);
  }, []);
  return cards;
}
