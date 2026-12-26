import { useEffect, useRef, useState } from "react";

/**
 * A search box's text, kept in the box while it is typed and reported once it settles, so typing renders only the box.
 * `commit` reports it at once.
 */
export default function useSearchDraft(
  query: string,
  onSearch: (query: string) => void,
  settleMs: number,
) {
  // What is typed but not searched yet; null once the list has it.
  const [draft, setDraft] = useState<string | null>(null);
  const timer = useRef<number>();
  useEffect(() => () => window.clearTimeout(timer.current), []);

  const search = (text: string) => {
    window.clearTimeout(timer.current);
    setDraft(null);
    onSearch(text);
  };

  return {
    text: draft ?? query,
    type: (text: string) => {
      setDraft(text);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => search(text), settleMs);
    },
    commit: () => {
      if (draft !== null) search(draft);
    },
  };
}
