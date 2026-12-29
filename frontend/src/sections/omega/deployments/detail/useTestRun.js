import { useCallback, useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, useScope } from "../api/queries";
import {
  TEST,
  TOKEN_CODES,
  afterQuestion,
  afterQuestionError,
  afterStart,
  afterStartError,
  isOpen,
  useTestRuns,
} from "../lib/testRuns";

const FIRST_QUESTION_MS = 2_000;
const MINUTE_MS = 60_000;

/**
 * Every 5 s, every 10 s after the first minute, every minute after ten or while
 * the agent is held, later when the server says so.
 */
function nextQuestionMs(startedAt, held, retryAfter) {
  const age = Date.now() - startedAt;
  let pause = MINUTE_MS;
  if (!held && age < MINUTE_MS) pause = 5_000;
  else if (!held && age < 10 * MINUTE_MS) pause = 10_000;
  return Math.max(pause, (retryAfter ?? 0) * 1_000);
}

/**
 * The test of one deployment, for everything on its page that shows it. One
 * runs at a time. One that goes on is asked for by its id until it has ended,
 * when the server can say (`test.followsRuns`) and while the page is open.
 */
export function useTestRun(id, offer) {
  const api = useDeploymentsApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const key = `${scope}:${id}`;
  const test = useTestRuns((state) => state.tests[key]) ?? null;
  const { begin, change, forget } = useTestRuns.getState();
  // The access token a followed run is asked with: in this page's memory, and
  // only until the run has ended.
  const [token, setToken] = useState(null);
  const [tokenAsked, setTokenAsked] = useState(false);

  const refresh = useCallback(() => {
    [deploymentKeys.one, deploymentKeys.metrics].forEach((keyOf) =>
      queryClient.invalidateQueries({ queryKey: keyOf(scope, id) }),
    );
  }, [queryClient, scope, id]);

  /** -> whether the server took the call. */
  const start = async (call) => {
    const startedAt = begin(key);
    if (startedAt === null) return false;
    let sent = false;
    let next;
    try {
      const answer = await api.invokeEndpoint(id, call, {
        onSend: () => {
          sent = true;
        },
      });
      next = afterStart(answer);
    } catch (error) {
      next = afterStartError(error, sent);
      if (TOKEN_CODES.includes(error?.code)) setTokenAsked(true);
    }
    setToken((next.phase === TEST.RUNNING && call.accessToken) || null);
    change(key, startedAt, next);
    refresh();
    return next.phase !== TEST.REFUSED;
  };

  const isRunning = test?.phase === TEST.RUNNING;
  const follows = isRunning && offer?.followsRuns === true;
  const needsToken =
    follows && !token && (test.needsToken || offer.needsToken === true);
  const asks = follows && !needsToken;
  // An agent that can be tested again can be asked again: at once, then.
  const takesTests = offer?.available === true;
  const runId = test?.runId;
  const startedAt = test?.startedAt;

  useEffect(() => {
    if (!asks) return undefined;
    let left = false;
    let timer = null;
    const ask = async () => {
      let next;
      let retryAfter = null;
      try {
        next = afterQuestion(
          await api.testRun(id, {
            runId,
            ...(token ? { accessToken: token } : {}),
          }),
          runId,
        );
      } catch (error) {
        next = afterQuestionError(error, runId);
        retryAfter = error?.retryAfter;
      }
      if (left) return;
      if (next.phase === TEST.RUNNING && !next.needsToken)
        timer = setTimeout(
          ask,
          nextQuestionMs(startedAt, next.held, retryAfter),
        );
      else setToken(null);
      change(key, startedAt, next);
      if (!isOpen(next)) refresh();
    };
    timer = setTimeout(ask, FIRST_QUESTION_MS);
    return () => {
      left = true;
      clearTimeout(timer);
    };
  }, [
    asks,
    takesTests,
    api,
    id,
    key,
    runId,
    startedAt,
    token,
    change,
    refresh,
  ]);

  return {
    test,
    isOpen: isOpen(test),
    isGoing: isRunning || test?.phase === TEST.SENDING,
    follows,
    needsToken,
    asksToken: offer?.needsToken === true || tokenAsked,
    start,
    /** Ask on with this token. */
    followWith: (accessToken) => {
      change(key, startedAt, { needsToken: false, note: null });
      setToken(accessToken);
    },
    /** Let the run go; the next test may start. */
    dismiss: () => {
      setToken(null);
      forget(key);
    },
  };
}
