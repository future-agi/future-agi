import { useCallback, useEffect, useLayoutEffect, useRef } from "react";

// A trace/span list read may start from the project source this browser
// remembered, before project detail confirms it. Such a read holds its
// response here: nothing from it reaches the grid, its columns, stores or
// callbacks until the source is confirmed. A hold resolves `true` once the
// source is confirmed, and `false` when it is released (the datasource was
// rebuilt or the grid unmounted), in which case the response is dropped.
export default function useSourceConfirmationHold(sourceConfirmed) {
  const confirmedRef = useRef(sourceConfirmed);
  confirmedRef.current = sourceConfirmed;
  const waitersRef = useRef(new Set());
  // Nothing aborts a list read on unmount, so its response can still arrive
  // afterwards. A hold taken then would never settle.
  const mountedRef = useRef(true);

  const settle = useCallback((confirmed) => {
    const waiters = [...waitersRef.current];
    waitersRef.current.clear();
    waiters.forEach((resolve) => resolve(confirmed));
  }, []);

  // Returns undefined when the source is already confirmed, so a confirmed
  // read keeps its timing; otherwise a promise of the hold's outcome. After
  // unmount it is already released.
  const waitForSourceConfirmation = useCallback(() => {
    if (confirmedRef.current) return undefined;
    if (!mountedRef.current) return Promise.resolve(false);
    return new Promise((resolve) => {
      waitersRef.current.add(resolve);
    });
  }, []);

  const releaseHeldRequests = useCallback(() => settle(false), [settle]);

  const hasHeldRequests = useCallback(() => waitersRef.current.size > 0, []);

  // A layout effect, so the held rows reach the grid before the paint that
  // makes it visible.
  useLayoutEffect(() => {
    if (sourceConfirmed) settle(true);
  }, [settle, sourceConfirmed]);

  useEffect(() => {
    // Set on every mount: StrictMode runs this effect's cleanup and setup
    // again on a live component.
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      releaseHeldRequests();
    };
  }, [releaseHeldRequests]);

  return { waitForSourceConfirmation, releaseHeldRequests, hasHeldRequests };
}
