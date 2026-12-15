import {
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";

import { checkAsk, launchAsk } from "src/api/simulate-environments/runAsks";

import {
  forgetLaunchKey,
  isRetryable,
  launchKeyOf,
  markAnswered,
  markUnanswered,
  mayHaveStarted,
  subscribe,
  unansweredOn,
} from "./askLaunch";
import { failureTextOf } from "./evalModel";

/*
  Check, then launch, one ask about a run's saved trials: what Ask a question
  and Use an evaluation share. Each change to the request throws the last check
  away and sends a new one once the person stops changing things; nothing is
  written by a check. Evaluate launches exactly the check shown.
*/

// A check waits this long after the last change, so typing doesn't send one a key.
const CHECK_DELAY_MS = 500;
// The server's refusal of a key it saw with another request: drop it, check again.
const KEY_REUSED = "launch_key_reused";
const MAY_HAVE_STARTED =
  "No answer came back, so it may have started: look for it in the results. Evaluate sends the same one again, not a second.";

/**
 * @param {object} o
 * @param {string} o.executionId the run
 * @param {object|null} o.body the request to check and launch; the same
 *   object for as long as its contents stay the same
 * @param {boolean} o.canCheck whether the request is complete and may be sent
 * @param {Set<string>} o.stale launch refusals that mean what the person saw is
 *   out of date, so it is checked again
 * @param {string} o.checkFailed what to say when a check fails with no reason
 * @param {string} o.launchFailed what to say when a launch fails with no reason
 * @param {(askId: string) => void} o.onLaunched
 * @param {() => void} [o.onMaybeLaunched] a launch got no answer and may have
 *   started an ask: read the results again
 * @returns `unanswered` stays true, through edits, a new composer on the run
 *   and a reload, until a launch on the run is answered or the ask it started
 *   is listed; `notice` is the last launch's failure, cleared by an edit, and
 *   a "may have started" notice also once the run's launch is settled
 */
export default function useAskCheck({
  executionId,
  body,
  canCheck,
  stale,
  checkFailed,
  launchFailed,
  onLaunched,
  onMaybeLaunched,
}) {
  const [check, setCheck] = useState(null);
  const [checking, setChecking] = useState(false);
  // The failed check: what to say, and whether sending it again may pass.
  const [failure, setFailure] = useState(null);
  // A launch failure stays on screen above the new check it caused.
  const [notice, setNotice] = useState(null);
  const [rechecks, setRechecks] = useState(0);
  const [launching, setLaunching] = useState(false);
  // A launch on this run got no answer, here, in a composer closed since, or
  // before a reload, and nothing has settled it since.
  const unanswered = useSyncExternalStore(subscribe, () =>
    unansweredOn(executionId),
  );
  // Settled (answered, or its ask listed), the run's keys may be gone: a press
  // would no longer send the same one again, so the notice can't say it does.
  useEffect(() => {
    if (!unanswered)
      setNotice((shown) => (shown === MAY_HAVE_STARTED ? null : shown));
  }, [unanswered]);
  // Only the latest check may land; a launch is never sent twice at once.
  const requestRef = useRef(0);
  const launchingRef = useRef(false);
  const bodyKey = useMemo(() => JSON.stringify(body), [body]);

  useEffect(() => {
    requestRef.current += 1;
    const request = requestRef.current;
    setCheck(null);
    setFailure(null);
    if (!canCheck) {
      setChecking(false);
      return undefined;
    }
    setChecking(true);
    const timer = setTimeout(async () => {
      try {
        const result = await checkAsk(executionId, body);
        if (request === requestRef.current) setCheck(result);
      } catch (failed) {
        if (request === requestRef.current)
          setFailure({
            text: failureTextOf(failed, checkFailed),
            retryable: isRetryable(failed),
          });
      } finally {
        if (request === requestRef.current) setChecking(false);
      }
    }, CHECK_DELAY_MS);
    return () => clearTimeout(timer);
  }, [body, canCheck, checkFailed, executionId, rechecks]);

  const launch = async () => {
    // A check is cleared whenever the request changes, so it is this body's.
    if (launchingRef.current || !check) return;
    launchingRef.current = true;
    setLaunching(true);
    setNotice(null);
    try {
      const launched = await launchAsk(executionId, body, {
        ...check,
        launchKey: launchKeyOf(executionId, bodyKey),
      });
      forgetLaunchKey(executionId, bodyKey);
      markAnswered(executionId);
      onLaunched(launched.id);
    } catch (failed) {
      if (mayHaveStarted(failed)) {
        // The key is kept, so sending it again returns the ask if it started.
        setNotice(MAY_HAVE_STARTED);
        markUnanswered(executionId, bodyKey);
        onMaybeLaunched?.();
      } else {
        setNotice(failureTextOf(failed, launchFailed));
        if (failed?.code === KEY_REUSED) {
          forgetLaunchKey(executionId, bodyKey);
          setRechecks((n) => n + 1);
        } else if (stale.has(failed?.code)) setRechecks((n) => n + 1);
      }
    } finally {
      launchingRef.current = false;
      setLaunching(false);
    }
  };

  return {
    check,
    checking,
    error: failure?.text ?? null,
    retryable: !!failure?.retryable,
    recheck: () => setRechecks((n) => n + 1),
    notice,
    clearNotice: () => setNotice(null),
    unanswered,
    launching,
    launch,
    // A check is cleared whenever a new one starts, so none shows while checking.
    canLaunch: !!check && !check.refusal && check.answers > 0 && !launching,
  };
}
