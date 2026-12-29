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
 *   enabled?: boolean,
 *   now?: () => number,
 * }} [options]
 * @returns {{ expired: boolean }}
 */
export function useConsoleSignInExpired({
  status,
  probe = probeSignInHealthz,
  enabled = true,
  now = Date.now,
} = {}) {
  const [expired, setExpired] = useState(false);

  const probeRef = useRef(probe);
  probeRef.current = probe;
  const nowRef = useRef(now);
  nowRef.current = now;
  const expiredRef = useRef(false);

  const generationRef = useRef(0);
  const probeSeqRef = useRef(0);
  const latestSettledSeqRef = useRef(0);

  const lastAnswerAtRef = useRef(null);
  const lastResumeAtRef = useRef(null);

  const confirmTimerRef = useRef(null);
  const confirmPendingRef = useRef(false);
  const confirmWaitingForVisibleRef = useRef(false);
  const pendingStatusCheckRef = useRef(false);

  // Shared check entry point so sibling effects (status transitions, periodic
  // polling, and future frame-hint triggers) reuse one state machine without
  // tearing down listeners or timers.
  const requestCheckRef = useRef(null);

  // Lifecycle, state machine, mount check (reason a), and visibility/focus
  // checks (reason c).
  useEffect(() => {
    if (!enabled) {
      expiredRef.current = false;
      setExpired(false);
      return undefined;
    }

    const runGeneration = generationRef.current + 1;
    generationRef.current = runGeneration;

    const clearConfirmTimer = () => {
      if (confirmTimerRef.current !== null) {
        clearTimeout(confirmTimerRef.current);
        confirmTimerRef.current = null;
      }
    };

    const runProbe = async ({ isConfirm }) => {
      const seq = probeSeqRef.current + 1;
      probeSeqRef.current = seq;

      let outcome;
      try {
        outcome = await probeRef.current();
      } catch {
        outcome = HEALTHZ_PROBE.SILENT;
      }

      if (generationRef.current !== runGeneration) return null;

      // Ignore an older normal check that resolved out of order after a newer
      // check already settled. While a confirming ask is pending no other check
      // starts, so the confirming ask's own answer is never dropped.
      if (!isConfirm && seq < latestSettledSeqRef.current) return null;
      latestSettledSeqRef.current = seq;
      lastAnswerAtRef.current = nowRef.current();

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
        lastResumeAtRef.current = nowRef.current();
        runProbe({ isConfirm: true });
        return;
      }

      if (confirmPendingRef.current) return;

      const currentTime = nowRef.current();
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

    // Reason (a): ask on mount when in view. If mounted hidden, lastAnswerAt
    // stays null so the first return to view asks at once.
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
  }, [enabled]);

  // Reason (a): ask whenever the frame's status transitions to timeout,
  // needsKey, or refused (no cooldown).
  const prevStatusRef = useRef(status);
  const prevEnabledRef = useRef(enabled);
  useEffect(() => {
    const previousStatus = prevStatusRef.current;
    const wasEnabled = prevEnabledRef.current;
    prevStatusRef.current = status;
    prevEnabledRef.current = enabled;
    if (!enabled || !wasEnabled) return;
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
  }, [enabled, status]);

  // Reason (d): periodic check every 60 seconds while in view only. Kept in
  // its own effect so it is easy to remove if periodic checks keep an
  // inactivity-based sign-in proxy session alive.
  useEffect(() => {
    if (!enabled) return undefined;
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
  }, [enabled]);

  return { expired: enabled && expired };
}
