import { useEffect, useState } from "react";

/**
 * True once `on` has been true for `ms` without a break. A status line that
 * says "Loading…" uses it to go quiet when a read is slow, so no screen
 * carries a permanent loading line.
 */
export default function useStaleAfter(on, ms) {
  const [stale, setStale] = useState(false);
  useEffect(() => {
    if (!on) {
      setStale(false);
      return undefined;
    }
    const timer = setTimeout(() => setStale(true), ms);
    return () => clearTimeout(timer);
  }, [on, ms]);
  return stale;
}
