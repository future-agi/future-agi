import { useCallback, useEffect, useRef } from "react";

// A saved score is written to Postgres, and `trajectdb pg-mirror` copies it to
// TrajectDB. The mirror sends batches (every 250 ms by default), so a refresh
// fired straight after a save can still read the row without its score, and
// grid auto-refresh is off by default. One more read after this delay shows it;
// nothing polls.
export const ANNOTATION_FOLLOW_UP_REFRESH_DELAY_MS = 2000;

/**
 * Returns a stable callback for "scores were saved": it runs `refresh` now and
 * `refreshFollowUp` (defaults to `refresh`) once after the follow-up delay. A
 * new save restarts the delay; unmounting cancels it.
 *
 * @param {Function} refresh
 * @param {Function} [refreshFollowUp]
 * @returns {Function}
 */
export function useAnnotationGridRefresh(refresh, refreshFollowUp) {
  const refreshRef = useRef(refresh);
  const refreshFollowUpRef = useRef(refreshFollowUp);
  const timerRef = useRef(null);

  useEffect(() => {
    refreshRef.current = refresh;
    refreshFollowUpRef.current = refreshFollowUp;
  }, [refresh, refreshFollowUp]);

  useEffect(() => () => clearTimeout(timerRef.current), []);

  return useCallback(() => {
    clearTimeout(timerRef.current);
    refreshRef.current?.();
    timerRef.current = setTimeout(() => {
      (refreshFollowUpRef.current || refreshRef.current)?.();
    }, ANNOTATION_FOLLOW_UP_REFRESH_DELAY_MS);
  }, []);
}
