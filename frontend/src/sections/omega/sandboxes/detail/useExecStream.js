import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { sandboxKeys } from "../api/queries";
import {
  END_WAIT_MS,
  EXEC_IDLE,
  GAVE_UP,
  applyExecEnd,
  applyExecEvent,
  awayExec,
  isExecLive,
  keptExec,
  mayStillRun,
  startExec,
  stoppedUnread,
} from "../lib/execOutput";
import { silenceWatch, STOP_WAIT_MS } from "../lib/silenceWatch";

/**
 * One command at a time for a sandbox. `run(command)` starts it and shows what
 * it prints; `cancel()` asks EE to signal the command's process group (the
 * stream then ends with an `exit` event marked cancelled). When nothing says
 * that a cancelled command has ended, the wait ends.
 *
 * Where the server `keeps` commands (`state.isKept`) it goes on when the page is
 * left, a lost connection is opened again, and `watch(kept)` shows one of the
 * sandbox's kept commands from its start. Elsewhere leaving the page closes the
 * stream, which EE treats as a cancel, and a silent connection is given up.
 *
 * `run(command, options, { waking, runningLimit })`: the sandbox is
 * hibernated and EE resumes it before the command starts. Once it has started
 * the sandbox runs again, so its record is read then, not at the next poll.
 */
export default function useExecStream(sandboxId, { keeps = false } = {}) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";
  const [state, setState] = useState(EXEC_IDLE);
  const stream = useRef(null);
  const latest = useRef(state);
  latest.current = state;

  useEffect(() => () => stream.current?.close(), []);
  useBeforeUnload(isExecLive(state) && !state.isKept);

  /** Shows `first`, and then what comes over the connection `open` makes. */
  const follow = useCallback(
    (first, open, { limit, onStarted } = {}) => {
      stream.current?.close();
      setState(first);
      let isKept = first.isKept;
      let lost = null;
      let handle = null;
      const giveUp = (why) => {
        lost = { ok: false, message: GAVE_UP[why] };
        handle.close();
      };
      const own = { close: () => handle.close(), giveUp };
      stream.current = own;
      // Another command may have taken this one's place on the page.
      const change = (next) => {
        if (stream.current === own) setState(next);
      };
      const silence = silenceWatch(() => {
        if (!isKept) {
          giveUp("silent");
          return;
        }
        change((current) => awayExec(current));
        handle.again();
        silence.heard();
      }, limit);
      silence.asked();
      if (isKept) silence.kept();
      handle = open({
        onAlive: silence.alive,
        onState: (failure) => change((current) => awayExec(current, failure)),
        onEvent: (event) => {
          silence.heard();
          change((current) => applyExecEvent(current, event));
          if (event?.event === "started") {
            isKept = Boolean(event.json?.isKept);
            if (isKept) silence.kept();
            onStarted?.();
          }
        },
      });
      handle.done
        .then((result) =>
          change((current) => applyExecEnd(current, lost ?? result)),
        )
        .catch(() => change((current) => applyExecEnd(current, { ok: false })))
        .finally(() => {
          silence.end();
          if (stream.current === own) stream.current = null;
          queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
        });
    },
    [queryClient, scope],
  );

  const run = useCallback(
    (command, options = {}, wake = {}) => {
      if (isExecLive(latest.current)) return;
      follow(
        startExec(command, wake),
        (listeners) =>
          api.exec(
            sandboxId,
            { command, ...options },
            { keep: keeps, ...listeners },
          ),
        {
          limit: options.timeoutSeconds,
          onStarted: () =>
            queryClient.invalidateQueries({
              queryKey: wake.waking
                ? sandboxKeys.one(scope, sandboxId)
                : sandboxKeys.sub(scope, sandboxId, "commands"),
            }),
        },
      );
    },
    [api, follow, keeps, sandboxId, queryClient, scope],
  );

  /** Closing a streamed command would stop it, so that one stays. */
  const canWatch = !isExecLive(state) || state.isKept;
  const watch = useCallback(
    (kept) => {
      const { status, isKept } = latest.current;
      if (isExecLive({ status }) && !isKept) return;
      follow(
        keptExec(kept),
        (listeners) => api.readCommand(sandboxId, kept.execId, listeners),
        { limit: kept.timeoutSeconds },
      );
    },
    [api, follow, sandboxId],
  );

  const [cancelling, setCancelling] = useState(false);
  const [cancelError, setCancelError] = useState(null);
  const cancel = useCallback(async () => {
    const { execId } = latest.current;
    if (!execId) return;
    const own = stream.current;
    const isUnread = mayStillRun(latest.current);
    // Stops waiting later, unless the end comes first.
    const giveUpIn = (ms, why) =>
      setTimeout(() => stream.current === own && own?.giveUp(why), ms);
    setCancelling(true);
    setCancelError(null);
    const stop = giveUpIn(STOP_WAIT_MS, "stop");
    try {
      await api.cancelExec(sandboxId, execId);
      if (isUnread) setState((now) => stoppedUnread(now, "Cancelled"));
    } catch (error) {
      clearTimeout(stop);
      if (error?.status !== 404) setCancelError(error.message);
      else if (isUnread) setState((now) => stoppedUnread(now, "Ended"));
      else giveUpIn(END_WAIT_MS, "over");
    } finally {
      setCancelling(false);
    }
  }, [api, sandboxId]);

  const clear = useCallback(() => {
    if (!isExecLive(latest.current)) setState(EXEC_IDLE);
  }, []);

  return {
    state,
    run,
    watch,
    canWatch,
    cancel,
    cancelling,
    cancelError,
    clear,
  };
}
