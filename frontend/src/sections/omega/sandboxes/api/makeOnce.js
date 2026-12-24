import { useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { OMEGA_STATE } from "../../shared/omegaStates";
import { wouldWait } from "../lib/notSent";
import { isSandboxMachineDown, sandboxErrorText } from "../lib/offerCopy";
import { PLACE_CHANGED, requestPlace } from "../lib/requestPlace";
import {
  isTransient,
  newIdempotencyKey,
  sandboxKeys,
  useSandboxMutation,
  useScope,
} from "./queries";

/**
 * How long after it was sent the same request may be sent again. The server
 * knows its key while the gateway waits for the answer and after it has
 * answered. In between, for work that takes longer, the key is forgotten and
 * the same request would be done a second time. The gateway waits 30 seconds
 * (OMEGA_WRITE_TIMEOUT_MS): a deployment that sets less needs less here too.
 */
const SAME_REQUEST_MS = 25_000;

/** Sends after a lost connection, over about ten seconds: Wi-Fi, VPN, train. */
const SENDS_WHEN_LOST = 5;

const NO_ANSWER_CODES = new Set([
  "omega_remote_timeout",
  "omega_remote_unreachable",
  "omega_gateway_failure",
]);

const TURNED_BACK_STATUS = new Set([401, 408]);
const TURNED_BACK_CODES = new Set([
  "session_exchange_unavailable",
  "session_exchange_refused",
  "session_exchange_throttled",
  "invalid_session_exchange_response",
  "omega_gateway_draining",
  "omega_issuer_unavailable",
  "omega_rate_limit_unavailable",
  "omega_body_budget_exceeded",
  "manifest_temporarily_unavailable",
  "verification_unavailable",
]);

const placeChanged = (error) => error?.message === PLACE_CHANGED;

/**
 * Turned back on the way (no sign-in key, a gateway that restarts), before the
 * server that knows the request. It says nothing about an earlier send. "Too
 * many" can come from both: the server's own is `rate_limited`.
 */
const turnedBack = (error) =>
  placeChanged(error) ||
  TURNED_BACK_STATUS.has(error?.status) ||
  TURNED_BACK_CODES.has(error?.code) ||
  (error?.status === 429 && error.code !== "rate_limited");

/** It was made at an earlier send, and the server no longer has the answer. */
export const isMade = (error) =>
  error?.code === "idempotency_conflict" &&
  error.detail?.reason === "answer_not_kept";

/** The server is still busy with the first send of this very request. */
const isStillWorking = (error) =>
  error?.code === "idempotency_conflict" && !isMade(error);

/** The server or the gateway stopped waiting for work that may go on. */
export const tookTooLong = (error) =>
  error?.status === 504 || error?.code === "omega_remote_timeout";

/** The gateway gave up on the server, which may go on with the work. */
const gatewayGaveUp = (error) =>
  error?.status === 504 ||
  (error?.status === 502 && !error.code) ||
  NO_ANSWER_CODES.has(error?.code);

/** An answer that broke off after its first part comes as a bare error. */
const brokeOff = (error) =>
  Boolean(error) &&
  error.state == null &&
  error.status == null &&
  !placeChanged(error);

/** The browser got nothing back at all, or not all of it. */
const connectionLost = (error) =>
  brokeOff(error) ||
  (error?.state === OMEGA_STATE.UNAVAILABLE &&
    error.status == null &&
    (error.code ?? "network_error") === "network_error");

/**
 * Nobody can say whether the work was done, or what came of it. A plain refusal
 * is an answer.
 */
export const isUnanswered = (error) =>
  isMade(error) ||
  isStillWorking(error) ||
  gatewayGaveUp(error) ||
  connectionLost(error) ||
  isSandboxMachineDown(error);

/** Soon after a lost answer, then slower while the server is still working. */
export const sendAgainDelay = (count) =>
  Math.min(400 * 2 ** Math.max(count, 0), 4000);

/**
 * Whether the page may send a request again by itself, `sinceSentMs` after its
 * key was sent for the first time. Asking again while the server is still
 * working, or when the connection is back, gives the answer once it is ready.
 * Never when the gateway gave up, the sandbox machine was out or the server
 * tried and failed: the work may have been done, and the server no longer
 * knows the key.
 */
export function maySendAgain(count, error, sinceSentMs) {
  if (sinceSentMs + sendAgainDelay(count) > SAME_REQUEST_MS) return false;
  if (isStillWorking(error)) return true;
  if (connectionLost(error)) return count < SENDS_WHEN_LOST;
  const begun = gatewayGaveUp(error) || error?.status === 502;
  return count < 1 && isTransient(error) && !begun;
}

/**
 * What to say after a failure. When it may have worked all the same: where to
 * look before pressing again, since another press can make another one.
 */
export function makeErrorText(error, { what, where }) {
  if (!isUnanswered(error)) return sandboxErrorText(error);
  if (isMade(error))
    return `${what} was made, but the answer did not arrive here. Look in ${where}.`;
  if (isStillWorking(error) || tookTooLong(error))
    return `${what} is taking longer than usual and may still come. Look in ${where} in a few minutes, and try again only if it is not there.`;
  const why = brokeOff(error)
    ? "The answer did not arrive complete."
    : sandboxErrorText(error);
  return `${why} ${what} may have been made all the same: look in ${where} in a few minutes, before you try again.`;
}

/**
 * A button that makes something: a copy, a snapshot, a sandbox. One press
 * makes one, however often it has to be sent, and a second press counts only
 * after the first has ended.
 *
 * `press(input)` starts it. `onMade(made, here)` and `onFailed(error)` follow;
 * `here` is false when the person has left the page of `subject` meanwhile.
 *
 * Every press is a request of its own, because the server repeats its old
 * answer to an old key, also a refusal. The exception is a form
 * (`sameFormSameKey`) pressed again unchanged after no answer came: with its
 * old key it gets what was made, if the server still knows it.
 */
export function useMakeOnce(
  run,
  { subject, sameFormSameKey = false, onMade, onFailed } = {},
) {
  const queryClient = useQueryClient();
  const scope = useScope();
  const last = useRef({});
  const open = useRef({ mounted: true, subject });
  open.current.subject = subject;
  useEffect(() => {
    const page = open.current;
    page.mounted = true;
    return () => {
      page.mounted = false;
    };
  }, []);

  const mutation = useSandboxMutation(
    async (api, { input, idempotencyKey }) => {
      const request = last.current;
      request.sentAt ??= Date.now();
      // A connection that is back, or a laptop that wakes up, only later. The
      // press itself is always sent.
      if (request.sent && Date.now() - request.sentAt > SAME_REQUEST_MS)
        throw request.failure;
      // Sent again from another workspace, it would make a second one there.
      if (requestPlace() !== request.place)
        throw request.failure ?? new Error(PLACE_CHANGED);
      request.sent = true;
      try {
        return await run(api, input, { idempotencyKey });
      } catch (error) {
        if (!turnedBack(error) || !isUnanswered(request.failure))
          request.failure = error;
        throw request.failure;
      }
    },
    {
      // The first send goes out at once. One whose answer was lost waits for
      // the connection, because only the server can say what became of it.
      networkMode: "offlineFirst",
      retry: (count, error) =>
        !wouldWait(error) &&
        maySendAgain(count, error, Date.now() - last.current.sentAt),
      retryDelay: sendAgainDelay,
      onSuccess: (made) =>
        onMade?.(
          made,
          open.current.mounted && open.current.subject === last.current.subject,
        ),
      onError: (error) => {
        last.current.unanswered = isUnanswered(error);
        // It may be in the lists already.
        if (last.current.unanswered)
          queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
        onFailed?.(error);
      },
      onSettled: () => {
        last.current.running = false;
      },
    },
  );

  const press = (input) => {
    const before = last.current;
    if (before.running) return;
    const body = JSON.stringify(input ?? null);
    const again = sameFormSameKey && before.unanswered && before.body === body;
    const idempotencyKey = again ? before.idempotencyKey : newIdempotencyKey();
    last.current = {
      running: true,
      idempotencyKey,
      body,
      subject,
      place: requestPlace(),
      // Still true when this press is turned back on the way.
      failure: again ? before.failure : null,
      // The server counts from the first send of the key.
      sentAt: again ? before.sentAt : null,
    };
    mutation.mutate({ input, idempotencyKey });
  };

  const reset = () => {
    last.current = {};
    mutation.reset();
  };

  return { press, reset, error: mutation.error, isPending: mutation.isPending };
}
