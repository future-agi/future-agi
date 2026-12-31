import { useCallback, useEffect, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";

import { MALFORMED_RESPONSE } from "../../shared/omegaClient";
import {
  OMEGA_STATE,
  OmegaError,
  isReauthNeeded,
} from "../../shared/omegaStates";
import { formatDateTime } from "../lib/format";
import { waitsForKey, wasNotSent, wouldWait } from "../lib/notSent";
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
 * How long after it was sent the page may send the same request again by
 * itself. A server of today knows its key until the work has ended and for a
 * day after that. An older one forgets it when the gateway stops waiting (30
 * seconds, OMEGA_WRITE_TIMEOUT_MS) and would do the same request a second time.
 */
const SAME_REQUEST_MS = 25_000;

/** After a wait this long for a sign-in key, nobody waits for another one. */
const LONG_WITHOUT_KEY_MS = 10_000;

/**
 * How long a press asks what became of an unanswered one before it. Later the
 * person has long seen what there is, and wants a new one.
 */
const ASK_AGAIN_MS = 120_000;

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
  Boolean(error?.signInExpired) ||
  placeChanged(error) ||
  TURNED_BACK_STATUS.has(error?.status) ||
  TURNED_BACK_CODES.has(error?.code) ||
  (error?.status === 429 && error.code !== "rate_limited");

/** It was made at an earlier send, and the server no longer has the answer. */
export const isMade = (error) =>
  error?.code === "idempotency_conflict" && error.reason === "answer_not_kept";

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

/** The first request is over, whatever became of it, and long ago. */
const isOver = ({ sentAt, failure }) =>
  Date.now() - sentAt > ASK_AGAIN_MS &&
  !isStillWorking(failure) &&
  !tookTooLong(failure);

/** An answer that broke off after its first part comes as a bare error. */
const brokeOff = (error) =>
  Boolean(error) &&
  error.state == null &&
  error.status == null &&
  !placeChanged(error);

/** The browser got nothing back at all, or not all of it. */
const connectionLost = (error) =>
  brokeOff(error) ||
  waitsForKey(error) ||
  (error?.state === OMEGA_STATE.UNAVAILABLE &&
    error.status == null &&
    (error.code ?? "network_error") === "network_error");

const isMalformedOk = (error) =>
  error?.code === MALFORMED_RESPONSE &&
  typeof error.status === "number" &&
  error.status >= 200 &&
  error.status < 300;

/**
 * Nobody can say whether the work was done, or what came of it. A plain refusal
 * is an answer.
 */
export const isUnanswered = (error) =>
  isMade(error) ||
  isStillWorking(error) ||
  gatewayGaveUp(error) ||
  connectionLost(error) ||
  isMalformedOk(error) ||
  Boolean(error?.leftBefore) ||
  (Boolean(error?.signInExpired) && !wasNotSent(error)) ||
  isSandboxMachineDown(error);

/**
 * Omega wants a confirmation before the request can be sent. On the failure of
 * an earlier send, which stays on screen, only a mark says so.
 */
const needsConfirmation = (error) =>
  isReauthNeeded(error) || Boolean(error?.reauthNeeded);

/** Soon after a lost answer, then slower while the server is still working. */
export const sendAgainDelay = (count) =>
  Math.min(400 * 2 ** Math.max(count, 0), 4000);

/**
 * Whether the page may send a request again by itself, `sinceSentMs` after its
 * key was sent for the first time. Asking again while the server is still
 * working, or when the connection is back, gives the answer once it is ready.
 * Never when the gateway gave up, the sandbox machine was out or the server
 * tried and failed: the work may have been done, and an older server no longer
 * knows the key.
 */
export function maySendAgain(count, error, sinceSentMs) {
  if (error?.signInExpired || needsConfirmation(error)) return false;
  if (sinceSentMs + sendAgainDelay(count) > SAME_REQUEST_MS) return false;
  if (isStillWorking(error)) return true;
  if (connectionLost(error)) return count < SENDS_WHEN_LOST;
  if (wasNotSent(error) && sinceSentMs > LONG_WITHOUT_KEY_MS) return false;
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
  const why =
    !error?.signInExpired && brokeOff(error)
      ? "The answer did not arrive complete."
      : sandboxErrorText(error);
  return `${why} ${what} may have been made all the same: look in ${where} in a few minutes, before you try again.`;
}

/** The same failure with other `marks`; the one on screen is never changed. */
function cloneWith(prev, marks) {
  if (prev instanceof OmegaError) {
    return Object.assign(
      new OmegaError({
        state: prev.state,
        status: prev.status,
        code: prev.code,
        reason: prev.reason,
        title: prev.title,
        message: prev.message,
        retryAfter: prev.retryAfter,
        detail: prev.detail,
      }),
      prev,
      marks,
    );
  }
  const copy = new Error(prev.message || "");
  if (prev.leftBefore) copy.leftBefore = true;
  return Object.assign(copy, marks);
}

function priorSendUnanswered() {
  return Object.assign(
    new OmegaError({
      state: OMEGA_STATE.ERROR,
      status: null,
      code: "prior_send_unanswered",
      message: "No answer came back from the earlier request.",
    }),
    { leftBefore: true },
  );
}

function markSignInExpired(prev, fallback) {
  if (!prev || typeof prev !== "object") return fallback;
  return cloneWith(prev, { signInExpired: true });
}

/** What a new press keeps of it: that no answer came, not what was in the way. */
function clearMarks(prev) {
  if (!prev?.signInExpired && !needsConfirmation(prev)) return prev;
  const cleared = cloneWith(prev, {
    signInExpired: false,
    reauthNeeded: false,
  });
  return isUnanswered(cleared) && !isReauthNeeded(cleared)
    ? cleared
    : priorSendUnanswered();
}

/**
 * After the press `again` nobody can say which of the two presses took it, so
 * the notice says from when it is: a person may need one of right now.
 */
export const snapshotTaken = (snapshot, again) =>
  again
    ? `The snapshot is there, taken ${formatDateTime(snapshot?.createdAt)}. Press again if you need a newer one.`
    : "Snapshot taken";

/**
 * The same for a copy: work done after it was made is not in it, so it is not
 * opened as if it were new.
 */
export const copyThere = (copy) =>
  `The copy is there, made ${formatDateTime(copy.createdAt)}. What you changed since is not in it. Press Fork again for a new one.`;

/**
 * Whether what a repeated answer names still exists: the server gives the first
 * answer for a day, also when a person has deleted the thing since.
 */
export const isSnapshotThere = async (api, sandboxId, snapshot) => {
  const list = await api.snapshots(sandboxId);
  const all = Array.isArray(list) ? list : list?.snapshots ?? [];
  return all.some(({ id }) => id === snapshot.id);
};
export const isCopyThere = (api, copy) =>
  api.get(copy.id).then(
    ({ state }) => state !== "destroyed",
    (error) => {
      if (error?.status === 404) return false;
      throw error;
    },
  );

const WAITS =
  "Your browser has no connection, and no answer has come yet. The page waits for the connection.";

/**
 * A button that makes something: a copy, a snapshot, a sandbox. One press
 * makes one, however often it has to be sent, and a second press counts only
 * after the first has ended.
 *
 * `press(input)` starts it. `onMade(made, { here, again })` and
 * `onFailed(error)` follow; `here` is false when the person has left the page
 * of `subject` meanwhile.
 *
 * Every press is a request of its own, except after one that got no answer:
 * then the next press sends that same request with its old key (`again`), and
 * the server gives what the first one made, or makes it now. If that is gone
 * (`isThere(api, made)` says so), the press makes a new one. The key is dropped
 * when the person has seen it (`looked`), has left the page, or knows that it
 * was made, and after two minutes unless the server may still be at work. A
 * form (`isForm`) that was changed is another request, and one that was not
 * says again that it was made.
 */
export function useMakeOnce(
  run,
  { subject, isForm = false, isThere, onMade, onFailed } = {},
) {
  const queryClient = useQueryClient();
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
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
    async (api) => {
      const request = last.current;
      const send = () => {
        const { input, idempotencyKey } = request;
        return run(api, input, { idempotencyKey });
      };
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
        const made = await send();
        if (!request.again || !isThere || (await isThere(api, made)))
          return made;
        Object.assign(request, {
          input: request.pressed,
          idempotencyKey: newIdempotencyKey(),
          again: false,
          failure: null,
          sentAt: Date.now(),
        });
        return await send();
      } catch (error) {
        if (error?.signInExpired) request.signInExpired = true;
        if (!turnedBack(error) || !isUnanswered(request.failure)) {
          request.failure = error;
        } else if (error?.signInExpired && !request.failure?.signInExpired) {
          request.failure = markSignInExpired(request.failure, error);
        } else if (isReauthNeeded(error)) {
          request.failure = cloneWith(request.failure, { reauthNeeded: true });
        }
        throw request.failure;
      }
    },
    {
      // The first send goes out at once. One whose answer was lost waits for
      // the connection, because only the server can say what became of it.
      networkMode: "offlineFirst",
      retry: (count, error) =>
        !last.current.signInExpired &&
        !wouldWait(error) &&
        maySendAgain(count, error, Date.now() - last.current.sentAt),
      retryDelay: sendAgainDelay,
      onSuccess: (made) =>
        onMade?.(made, {
          here:
            open.current.mounted &&
            open.current.subject === last.current.subject,
          again: last.current.again,
        }),
      onError: (error) => {
        const unanswered = isUnanswered(error);
        last.current.unanswered =
          unanswered && !last.current.isSeen && (isForm || !isMade(error));
        // It may be in the lists already.
        if (unanswered)
          queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
        onFailed?.(error);
      },
      onSettled: () => {
        last.current.running = false;
      },
    },
  );

  const waits = mutation.isPaused;
  useEffect(() => {
    if (!waits) return undefined;
    const notice = enqueueSnackbar(WAITS, {
      variant: "warning",
      persist: true,
    });
    return () => closeSnackbar(notice);
  }, [waits, enqueueSnackbar, closeSnackbar]);

  const press = (input) => {
    const before = last.current;
    if (before.running) return;
    const again =
      Boolean(before.unanswered) &&
      before.subject === subject &&
      (isForm
        ? JSON.stringify(before.input) === JSON.stringify(input)
        : !isOver(before));
    const request = again
      ? { input: before.input, idempotencyKey: before.idempotencyKey }
      : { input, idempotencyKey: newIdempotencyKey() };
    last.current = {
      ...request,
      pressed: input,
      running: true,
      again,
      subject,
      place: requestPlace(),
      // Still true when this press is turned back on the way.
      failure: again ? clearMarks(before.failure) : null,
      // An older server counts from the first send of the key.
      sentAt: again ? before.sentAt : null,
    };
    mutation.mutate();
  };

  /** The person has seen what became of it: the next press is a new request. */
  const looked = useCallback(() => {
    last.current.isSeen = true;
    last.current.unanswered = false;
  }, []);

  const reset = () => {
    last.current = {};
    mutation.reset();
  };

  return {
    press,
    looked,
    reset,
    error: mutation.error,
    isPending: mutation.isPending,
  };
}
