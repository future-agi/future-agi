import { useCallback, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useBeforeUnload } from "src/hooks/useBeforeUnload";

import { useSandboxesApi } from "../api/SandboxesApiContext";
import { sandboxKeys } from "../api/queries";
import {
  EXEC_IDLE,
  applyExecEnd,
  applyExecEvent,
  isExecLive,
  startExec,
} from "../lib/execOutput";

/**
 * One streamed command at a time for a sandbox. `run(command)` opens the exec
 * SSE stream; `cancel()` asks EE to signal the command's process group (the
 * stream then ends with an `exit` event marked cancelled). Leaving the page
 * closes the stream, which EE treats as a cancel too.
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
      const handle = api.exec(
        sandboxId,
        { command, ...options },
        {
          onEvent: (event) => {
            setState((current) => applyExecEvent(current, event));
            if (wake.waking && event?.event === "started") {
              queryClient.invalidateQueries({
                queryKey: sandboxKeys.one(scope, sandboxId),
              });
            }
          },
        },
      );
      stream.current = handle;
      handle.done
        .then((result) => setState((current) => applyExecEnd(current, result)))
        .catch(() =>
          setState((current) => applyExecEnd(current, { ok: false })),
        )
        .finally(() => {
          if (stream.current === handle) stream.current = null;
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
    setCancelling(true);
    setCancelError(null);
    try {
      await api.cancelExec(sandboxId, execId);
    } catch (error) {
      setCancelError(error.message);
    } finally {
      setCancelling(false);
    }
  }, [api, sandboxId]);

  const clear = useCallback(() => {
    if (!isExecLive(latest.current)) setState(EXEC_IDLE);
  }, []);

  return { state, run, cancel, cancelling, cancelError, clear };
}
