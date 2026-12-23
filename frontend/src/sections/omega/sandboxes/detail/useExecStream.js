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
  isExecLive,
  startExec,
} from "../lib/execOutput";
import { silenceWatch, STOP_WAIT_MS } from "../lib/silenceWatch";

/**
 * One streamed command at a time for a sandbox. `run(command)` opens the exec
 * SSE stream; `cancel()` asks EE to signal the command's process group (the
 * stream then ends with an `exit` event marked cancelled). Leaving the page
 * closes the stream, which EE treats as a cancel too. When the connection goes
 * silent, or nothing says that a cancelled command has ended, the wait ends.
 *
 * `run(command, options, { waking, runningLimit })`: the sandbox is
 * hibernated and EE resumes it before the command starts. Once it has started
 * the sandbox runs again, so its record is read then, not at the next poll.
 */
export default function useExecStream(sandboxId) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const scope = currentWorkspaceId ?? "none";
  const [state, setState] = useState(EXEC_IDLE);
  const stream = useRef(null);
  const latest = useRef(state);
  latest.current = state;

  useEffect(() => () => stream.current?.close(), []);
  useBeforeUnload(isExecLive(state));

  const run = useCallback(
    (command, options = {}, wake = {}) => {
      if (isExecLive(latest.current)) return;
      stream.current?.close();
      setState(startExec(command, wake));
      let lost = null;
      let handle = null;
      const giveUp = (why) => {
        lost = { ok: false, message: GAVE_UP[why] };
        handle.close();
      };
      const silence = silenceWatch(
        () => giveUp("silent"),
        options.timeoutSeconds,
      );
      silence.asked();
      handle = api.exec(
        sandboxId,
        { command, ...options },
        {
          onAlive: silence.alive,
          onEvent: (event) => {
            silence.heard();
            setState((current) => applyExecEvent(current, event));
            if (wake.waking && event?.event === "started") {
              queryClient.invalidateQueries({
                queryKey: sandboxKeys.one(scope, sandboxId),
              });
            }
          },
        },
      );
      const own = { close: () => handle.close(), giveUp };
      stream.current = own;
      handle.done
        .then((result) =>
          setState((current) => applyExecEnd(current, lost ?? result)),
        )
        .catch(() =>
          setState((current) => applyExecEnd(current, { ok: false })),
        )
        .finally(() => {
          silence.end();
          if (stream.current === own) stream.current = null;
          queryClient.invalidateQueries({ queryKey: sandboxKeys.all(scope) });
        });
    },
    [api, sandboxId, queryClient, scope],
  );

  const [cancelling, setCancelling] = useState(false);
  const [cancelError, setCancelError] = useState(null);
  const cancel = useCallback(async () => {
    const { execId } = latest.current;
    if (!execId) return;
    const own = stream.current;
    // Stops waiting later, unless the end comes first.
    const giveUpIn = (ms, why) =>
      setTimeout(() => stream.current === own && own?.giveUp(why), ms);
    setCancelling(true);
    setCancelError(null);
    const stop = giveUpIn(STOP_WAIT_MS, "stop");
    try {
      await api.cancelExec(sandboxId, execId);
    } catch (error) {
      clearTimeout(stop);
      if (error?.status === 404) giveUpIn(END_WAIT_MS, "over");
      else setCancelError(error.message);
    } finally {
      setCancelling(false);
    }
  }, [api, sandboxId]);

  const clear = useCallback(() => {
    if (!isExecLive(latest.current)) setState(EXEC_IDLE);
  }, []);

  return { state, run, cancel, cancelling, cancelError, clear };
}
