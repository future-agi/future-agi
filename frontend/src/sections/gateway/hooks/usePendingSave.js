import { useCallback, useEffect, useRef, useState } from "react";

// One save at a time per form, with ownership.
//
// A request carries a token for the form it belongs to: the form's
// generation (bumped by `reset()` when the form is reopened, closed or
// replaced) and the request's own id. A reply is applied only while its
// token is still the form's latest; a late reply for an older token never
// overwrites newer state (it goes to `onStale`).
//
// While a save is pending the form shows it (`pending`) and keeps the
// user's edits: `submitted` is the snapshot that was sent, so the form can
// tell (`changedSince`) whether the draft moved on while the request was in
// flight, and keep those newer edits instead of discarding them.
//
// A request with no reply within `timeoutMs` stops being pending: status
// becomes "timeout" with a plain message, so the dialog can be closed or the
// save retried. Never a stuck dialog. If that reply still arrives and the
// form has not moved on (no reset, no newer request), it is applied as
// usual; otherwise it goes to `onStale`.

export const PENDING_SAVE_TIMEOUT_MS = 30000;

export const PENDING_SAVE_TIMEOUT_MESSAGE =
  "The server did not reply. Your changes are still here. Try again.";

export class PendingSaveTimeoutError extends Error {
  constructor(ms) {
    super(PENDING_SAVE_TIMEOUT_MESSAGE);
    this.name = "PendingSaveTimeoutError";
    this.code = "pending_save_timeout";
    this.timeoutMs = ms;
  }
}

export const isPendingSaveTimeout = (error) =>
  error instanceof PendingSaveTimeoutError ||
  error?.code === "pending_save_timeout";

const defaultEquals = (a, b) => {
  if (Object.is(a, b)) return true;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
};

const IDLE = Object.freeze({
  status: "idle",
  submitted: undefined,
  error: null,
});

/**
 * @param {{timeoutMs?: number, equals?: (a: any, b: any) => boolean}} [options]
 * @returns {{
 *   status: "idle"|"pending"|"timeout"|"error",
 *   pending: boolean,
 *   timedOut: boolean,
 *   error: any,
 *   submitted: any,
 *   run: (snapshot: any, request: () => Promise<any>, handlers?: {
 *     onSuccess?: (result: any, token: object) => void,
 *     onError?: (error: any, token: object) => void,
 *     onStale?: (outcome: {ok: boolean, result?: any, error?: any}, token: object) => void,
 *   }) => object|null,
 *   isCurrent: (token: object) => boolean,
 *   changedSince: (draft: any) => boolean,
 *   reset: () => void,
 *   clearError: () => void,
 * }}
 */
export function usePendingSave({
  timeoutMs = PENDING_SAVE_TIMEOUT_MS,
  equals = defaultEquals,
} = {}) {
  const generation = useRef(0);
  const latest = useRef(null);
  const inFlight = useRef(null);
  const nextId = useRef(0);
  const mounted = useRef(true);
  const [state, setState] = useState(IDLE);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      generation.current += 1;
      if (inFlight.current?.timer) clearTimeout(inFlight.current.timer);
      inFlight.current = null;
    };
  }, []);

  const setIfMounted = (next) => {
    if (mounted.current) setState(next);
  };

  const isCurrent = useCallback(
    (token) =>
      Boolean(token) &&
      token.generation === generation.current &&
      latest.current?.id === token.id,
    [],
  );

  const reset = useCallback(() => {
    generation.current += 1;
    if (inFlight.current?.timer) clearTimeout(inFlight.current.timer);
    inFlight.current = null;
    latest.current = null;
    setIfMounted(IDLE);
  }, []);

  const clearError = useCallback(() => {
    setState((prev) =>
      prev.status === "error" || prev.status === "timeout" ? IDLE : prev,
    );
  }, []);

  const run = useCallback(
    (snapshot, request, handlers = {}) => {
      // One save at a time: a second submit while one is pending is ignored.
      if (inFlight.current) return null;
      nextId.current += 1;
      const token = {
        id: nextId.current,
        generation: generation.current,
        snapshot,
      };
      latest.current = token;
      const flight = { token, timer: null };
      inFlight.current = flight;
      setIfMounted({ status: "pending", submitted: snapshot, error: null });

      const release = () => {
        if (flight.timer) clearTimeout(flight.timer);
        flight.timer = null;
        if (inFlight.current === flight) inFlight.current = null;
      };

      if (timeoutMs > 0 && Number.isFinite(timeoutMs)) {
        flight.timer = setTimeout(() => {
          flight.timer = null;
          if (inFlight.current !== flight || !isCurrent(token)) return;
          // Stop blocking the form; a later reply may still land (above).
          inFlight.current = null;
          const error = new PendingSaveTimeoutError(timeoutMs);
          setIfMounted({ status: "timeout", submitted: snapshot, error });
          handlers.onError?.(error, token);
        }, timeoutMs);
      }

      let promise;
      try {
        promise = Promise.resolve(request(token));
      } catch (error) {
        promise = Promise.reject(error);
      }
      promise.then(
        (result) => {
          release();
          if (!isCurrent(token)) {
            handlers.onStale?.({ ok: true, result }, token);
            return;
          }
          setIfMounted(IDLE);
          handlers.onSuccess?.(result, token);
        },
        (error) => {
          release();
          if (!isCurrent(token)) {
            handlers.onStale?.({ ok: false, error }, token);
            return;
          }
          setIfMounted({ status: "error", submitted: snapshot, error });
          handlers.onError?.(error, token);
        },
      );
      return token;
    },
    [isCurrent, timeoutMs],
  );

  const changedSince = useCallback(
    (draft) => state.submitted !== undefined && !equals(state.submitted, draft),
    [equals, state.submitted],
  );

  return {
    status: state.status,
    pending: state.status === "pending",
    timedOut: state.status === "timeout",
    error: state.error,
    submitted: state.submitted,
    run,
    isCurrent,
    changedSince,
    reset,
    clearError,
  };
}

export default usePendingSave;
