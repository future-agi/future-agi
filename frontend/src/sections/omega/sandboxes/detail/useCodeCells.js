import { useCallback, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { OmegaError } from "src/sections/omega/shared";

import { sandboxKeys, useScope } from "../api/queries";
import { useSandboxesApi } from "../api/SandboxesApiContext";
import {
  applyCodeEvent,
  buildExecCommand,
  CELLS_KEPT,
  CODE_START,
  finishCell,
  freshReason,
  isCellLive,
  keepsNoVariables,
  lostVariables,
  newCell,
  runProblem,
} from "../lib/codeCells";
import { resumeErrorText } from "../lib/offerCopy";

function eventPayload(event) {
  if (event?.json && typeof event.json === "object") return event.json;
  if (event?.data && typeof event.data === "object") return event.data;
  if (typeof event?.data === "string") {
    try {
      const parsed = JSON.parse(event.data);
      if (parsed && typeof parsed === "object") return parsed;
    } catch {
      return { data: event.data };
    }
  }
  return {};
}

/** Runs a command and answers like `api.runCode`: how it ended, or it throws. */
async function runInNewProcess(api, sandboxId, input, { signal, onEvent }) {
  let exit = null;
  let streamError = null;
  const handle = api.exec(sandboxId, input, {
    signal,
    onEvent: (event) => {
      const payload = eventPayload(event);
      if (event?.event === "exit") exit = payload;
      else if (event?.event === "error")
        streamError =
          typeof payload.message === "string"
            ? payload.message
            : "Command execution failed.";
      else onEvent(event?.event, payload);
    },
  });
  const ended = await handle?.done;
  if (ended && ended.ok === false) throw new OmegaError(ended);
  if (streamError && !exit) throw new Error(streamError);
  // No `exit` event: the stream was cut before the sandbox reported a status.
  // Never present that as a successful `exit 0`.
  return exit ?? { incomplete: true };
}

let made = 0;
const newCellId = () => {
  made += 1;
  return `cell_${Date.now().toString(36)}_${made}`;
};

/** The live runs, by cell. They outlive the tab, so they are not kept in it. */
const runs = new Map();

const keyOf = (scope, sandboxId) => ["omega-sandbox-code", scope, sandboxId];

/**
 * The Code runner of one sandbox. The text, the cells and the running cell are
 * kept in the page's memory (never in the browser's storage), so another tab
 * or page of the app doesn't lose them and a running cell goes on filling.
 * Signing out clears them.
 */
export default function useCodeCells(sandbox, { limits = null } = {}) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const id = sandbox.id;
  const key = useMemo(() => keyOf(scope, id), [scope, id]);
  const { data: state } = useQuery({
    queryKey: key,
    queryFn: () => CODE_START,
    enabled: false,
    initialData: CODE_START,
    staleTime: Infinity,
    gcTime: Infinity,
  });
  const running = state.cells.find(isCellLive) ?? null;

  const update = useCallback(
    (patch) =>
      queryClient.setQueryData(key, (current) =>
        // Gone after signing out: a run that ends later brings nothing back.
        current ? { ...current, ...patch(current) } : undefined,
      ),
    [queryClient, key],
  );
  const run = useCallback(
    async ({ resume = false } = {}) => {
      const now = queryClient.getQueryData(key) ?? CODE_START;
      const code = now.code.trim();
      if (!code || now.cells.some(isCellLive)) return;
      const { language } = now;
      const limit = limits ? now.limit ?? limits.default : null;
      const started = performance.now();
      const cell = newCell({
        id: newCellId(),
        language,
        code,
        limit,
        startedAt: Date.now(),
        waking: resume,
      });
      const controller = new AbortController();
      runs.set(cell.id, controller);
      update(({ cells }) => ({
        problem: null,
        restarted: false,
        cells: [cell, ...cells].slice(0, CELLS_KEPT),
      }));
      const patch = (change) =>
        update(({ cells }) => ({
          cells: cells.map((one, index) => {
            if (one.id !== cell.id) return one;
            const next = change(one);
            const earlier = cells.slice(index + 1);
            return { ...next, lostVariables: lostVariables(next, earlier) };
          }),
        }));
      const onEvent = (name, payload) =>
        patch((one) => applyCodeEvent(one, name, payload));
      const timeout = limit ? { timeoutSeconds: limit } : {};
      const options = { signal: controller.signal, onEvent };
      // A cell that never ran is not kept: its text is still in the editor.
      const refused = (problem) =>
        update(({ cells }) => ({
          problem,
          cells: cells.filter((one) => one.id !== cell.id),
        }));
      try {
        if (resume) {
          try {
            await api.resume(id);
          } catch (error) {
            refused({ kind: "asleep", message: resumeErrorText(error) });
            return;
          }
          patch((one) => ({ ...one, status: "starting" }));
          // The page's header follows: the sandbox runs again.
          void queryClient.invalidateQueries({
            queryKey: sandboxKeys.one(scope, id),
          });
        }
        let answer = null;
        if (language === "python" && !now.fresh && api.runCode) {
          patch((one) => ({ ...one, kernel: true }));
          try {
            answer = await api.runCode(
              id,
              { language: "python", code, ...timeout },
              options,
            );
          } catch (error) {
            if (!keepsNoVariables(error) || !api.exec) throw error;
            update(() => ({ fresh: freshReason(error) }));
            patch((one) => ({ ...one, kernel: false }));
          }
        }
        answer ??= await runInNewProcess(
          api,
          id,
          { command: buildExecCommand(language, code), ...timeout },
          options,
        );
        // Stopped before the sandbox said it had started.
        if (controller.signal.aborted && answer.incomplete)
          answer = {
            ...answer,
            incomplete: false,
            failure: "",
            cancelled: true,
          };
        patch((one) =>
          finishCell(one, answer, Math.round(performance.now() - started)),
        );
      } catch (error) {
        refused({ ...runProblem(error), error });
      } finally {
        runs.delete(cell.id);
        void queryClient.invalidateQueries({
          queryKey: sandboxKeys.all(scope),
        });
      }
    },
    [api, id, key, limits, queryClient, scope, update],
  );

  const [stopping, setStopping] = useState(null);
  const [stopError, setStopError] = useState(null);
  const stop = useCallback(async () => {
    const cell = (queryClient.getQueryData(key) ?? CODE_START).cells.find(
      isCellLive,
    );
    if (!cell) return;
    setStopError(null);
    if (!cell.execId || !api.cancelExec) {
      // Nothing to name yet: closing the call stops what it started.
      runs.get(cell.id)?.abort();
      return;
    }
    setStopping(cell.id);
    try {
      await api.cancelExec(id, cell.execId);
    } catch (error) {
      setStopError(error.message);
      setStopping(null);
    }
  }, [api, id, key, queryClient]);

  const [restarting, setRestarting] = useState(false);
  /** Python starts anew; whatever still runs in it stops. */
  const restart = useCallback(async () => {
    setRestarting(true);
    try {
      await api.restartCode(id);
      update(() => ({ problem: null, restarted: true }));
    } catch (error) {
      update(() => ({ problem: runProblem(error), restarted: false }));
    } finally {
      setRestarting(false);
    }
  }, [api, id, update]);

  return {
    ...state,
    running,
    restart: api.restartCode ? restart : null,
    restarting,
    run,
    stop,
    stopping: running !== null && stopping === running.id,
    stopError: running !== null ? stopError : null,
    change: (patch) => update(() => patch),
    clear: () => update(({ cells }) => ({ cells: cells.filter(isCellLive) })),
  };
}
