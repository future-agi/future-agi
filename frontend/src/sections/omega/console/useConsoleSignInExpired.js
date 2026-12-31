// Watches whether a sign-in proxy in front of this site has ended the session
// while the Console page is open. Asks this site's own health address via
// probeSignInHealthz() while the page is mounted and in view (whatever status
// the frame is in) and confirms a first EXPIRED answer after 2 seconds before
// showing the message.
import { useEffect, useRef, useState } from "react";

import { EMBED_STATUS } from "src/sections/omega/embed";
import { HEALTHZ_PROBE, probeSignInHealthz } from "src/sections/omega/shared";

export const CONFIRM_DELAY_MS = 2000;
export const RESUME_COOLDOWN_MS = 30000;
export const RESUME_COALESCE_MS = 2000;
export const POLL_INTERVAL_MS = 60000;

export const TRIGGER_STATUSES = Object.freeze([
  EMBED_STATUS.timeout,
  EMBED_STATUS.needsKey,
  EMBED_STATUS.refused,
]);

const TRIGGER_STATUS_SET = new Set(TRIGGER_STATUSES);

function isPageVisible() {
  return (
    typeof document !== "undefined" && document.visibilityState === "visible"
  );
}

/**
 * Checks whether a sign-in proxy session has expired while the Console page is
 * mounted and in view.
 *
 * @param {{
 *   status?: string,
 *   probe?: () => Promise<string>,
 * }} [options]
 * @returns {{ expired: boolean }}
 */
export function useConsoleSignInExpired({
  status,
  probe = probeSignInHealthz,
} = {}) {
  const [expired, setExpired] = useState(false);

  const probeRef = useRef(probe);
  probeRef.current = probe;
  const expiredRef = useRef(false);

  const generationRef = useRef(0);

  const lastAnswerAtRef = useRef(null);
  const lastResumeAtRef = useRef(null);

  const confirmTimerRef = useRef(null);
  const confirmPendingRef = useRef(false);
  const confirmWaitingForVisibleRef = useRef(false);
  const pendingStatusCheckRef = useRef(false);

  // Shared check entry point so sibling effects (status transitions and
  // periodic polling) reuse one state machine without tearing down listeners
  // or timers.
  const requestCheckRef = useRef(null);

  // Lifecycle, state machine, mount check, and visibility/focus checks.
  useEffect(() => {
    const runGeneration = generationRef.current + 1;
    generationRef.current = runGeneration;

    const clearConfirmTimer = () => {
      if (confirmTimerRef.current !== null) {
        clearTimeout(confirmTimerRef.current);
        confirmTimerRef.current = null;
      }
    };

    const runProbe = async ({ isConfirm }) => {
      let outcome;
      try {
        outcome = await probeRef.current();
      } catch {
        outcome = HEALTHZ_PROBE.SILENT;
      }

      if (generationRef.current !== runGeneration) return null;

      if (outcome !== HEALTHZ_PROBE.SILENT) {
        lastAnswerAtRef.current = Date.now();
      }

      if (isConfirm) {
        confirmPendingRef.current = false;
        confirmWaitingForVisibleRef.current = false;
        if (outcome === HEALTHZ_PROBE.EXPIRED) {
          expiredRef.current = true;
          setExpired(true);
        } else if (outcome === HEALTHZ_PROBE.LIVE) {
          expiredRef.current = false;
          setExpired(false);
        }
        return outcome;
      }

      // Drop non-confirm answers that settle while a 2-second confirmation is
      // already pending so they cannot spoof confirmation or reset the timer.
      if (confirmPendingRef.current) return outcome;

      if (outcome === HEALTHZ_PROBE.EXPIRED) {
        if (!expiredRef.current) {
          confirmPendingRef.current = true;
          confirmWaitingForVisibleRef.current = false;
          pendingStatusCheckRef.current = false;
          confirmTimerRef.current = setTimeout(() => {
            confirmTimerRef.current = null;
            if (generationRef.current !== runGeneration) return;
            if (!isPageVisible()) {
              confirmWaitingForVisibleRef.current = true;
              return;
            }
            runProbe({ isConfirm: true });
          }, CONFIRM_DELAY_MS);
        }
      } else if (outcome === HEALTHZ_PROBE.LIVE) {
        if (expiredRef.current) {
          expiredRef.current = false;
          setExpired(false);
        }
      }

      return outcome;
    };

    const requestCheck = () => {
      if (generationRef.current !== runGeneration) return null;
      if (!isPageVisible()) return null;
      if (confirmPendingRef.current) return null;
      pendingStatusCheckRef.current = false;
      return runProbe({ isConfirm: false });
    };

    requestCheckRef.current = requestCheck;

    const handleResume = () => {
      if (!isPageVisible()) return;

      if (confirmWaitingForVisibleRef.current) {
        confirmWaitingForVisibleRef.current = false;
        pendingStatusCheckRef.current = false;
        lastResumeAtRef.current = Date.now();
        runProbe({ isConfirm: true });
        return;
      }

      if (confirmPendingRef.current) return;

      const currentTime = Date.now();
      if (pendingStatusCheckRef.current) {
        pendingStatusCheckRef.current = false;
        lastResumeAtRef.current = currentTime;
        runProbe({ isConfirm: false });
        return;
      }

      if (
        lastResumeAtRef.current !== null &&
        currentTime - lastResumeAtRef.current < RESUME_COALESCE_MS
      ) {
        return;
      }

      const lastAnswerAt = lastAnswerAtRef.current;
      const shouldAsk =
        expiredRef.current ||
        lastAnswerAt === null ||
        currentTime - lastAnswerAt > RESUME_COOLDOWN_MS;

      if (!shouldAsk) return;

      lastResumeAtRef.current = currentTime;
      runProbe({ isConfirm: false });
    };

    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleResume);
    }
    if (typeof window !== "undefined") {
      window.addEventListener("focus", handleResume);
    }

    // Ask on mount when in view. If mounted hidden, lastAnswerAt stays null so
    // the first return to view asks at once.
    requestCheck();

    return () => {
      generationRef.current += 1;
      requestCheckRef.current = null;
      clearConfirmTimer();
      confirmPendingRef.current = false;
      confirmWaitingForVisibleRef.current = false;
      pendingStatusCheckRef.current = false;
      lastAnswerAtRef.current = null;
      lastResumeAtRef.current = null;
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleResume);
      }
      if (typeof window !== "undefined") {
        window.removeEventListener("focus", handleResume);
      }
    };
  }, []);

  // Ask whenever the frame's status transitions to timeout, needsKey, or
  // refused (no cooldown).
  const prevStatusRef = useRef(status);
  useEffect(() => {
    const previousStatus = prevStatusRef.current;
    prevStatusRef.current = status;
    if (previousStatus === status) return;
    if (TRIGGER_STATUS_SET.has(status)) {
      if (!isPageVisible()) {
        if (!confirmPendingRef.current) {
          pendingStatusCheckRef.current = true;
        }
        return;
      }
      pendingStatusCheckRef.current = false;
      requestCheckRef.current?.();
    } else if (status === EMBED_STATUS.connected) {
      pendingStatusCheckRef.current = false;
    }
  }, [status]);

  // Periodic check every 60 seconds while in view only. Kept in its own effect
  // so it is easy to remove if periodic checks keep an inactivity-based
  // sign-in proxy session alive.
  useEffect(() => {
    let intervalId = null;

    const stop = () => {
      if (intervalId !== null) {
        clearInterval(intervalId);
        intervalId = null;
      }
    };

    const start = () => {
      if (intervalId !== null || !isPageVisible()) return;
      intervalId = setInterval(() => {
        if (!isPageVisible()) return;
        requestCheckRef.current?.();
      }, POLL_INTERVAL_MS);
    };

    const onVisibilityChange = () => {
      if (isPageVisible()) {
        start();
      } else {
        stop();
      }
    };

    start();
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }

    return () => {
      stop();
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", onVisibilityChange);
      }
    };
  }, []);

  return { expired };
}
