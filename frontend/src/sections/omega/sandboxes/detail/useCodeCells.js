import { useCallback, useMemo, useReducer, useState } from "react";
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
  hasNoSession,
  isAnswerLost,
  isCellLive,
  keepsNoVariables,
  lostVariables,
  newCell,
  restartProblem,
  runProblem,
} from "../lib/codeCells";
import { resumeErrorText } from "../lib/offerCopy";
import { personId } from "../lib/person";
import { silenceWatch, STOP_WAIT_MS } from "../lib/silenceWatch";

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
async function runInNewProcess(api, sandboxId, input, options) {
  const { signal, onAlive, onEvent } = options;
  let exit = null;
  let streamError = null;
  const handle = api.exec(sandboxId, input, {
    signal,
    onAlive,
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
  // A connection that breaks after the end changes nothing.
  if (exit) return exit;
  if (ended && ended.ok === false) throw new OmegaError(ended);
  if (streamError) throw new Error(streamError);
  // No `exit` event: the stream was cut before the sandbox reported a status.
  // Never present that as a successful `exit 0`.
  return { incomplete: true };
}

let made = 0;
const newCellId = () => {
  made += 1;
  return `cell_${Date.now().toString(36)}_${made}`;
};

/** The live runs, by cell. They outlive the tab, so they are not kept in it. */
const runs = new Map();

/** Output that comes within this time is drawn in one go. */
const DRAW_MS = 100;

/** The end of a cell that is over may still be on its way. */
const END_WAIT_MS = 3000;

/** Why the page stopped waiting for the end of a cell. */
const GAVE_UP = {
  silent:
    "The connection to the sandbox was lost without a word, so this page stopped waiting. The code may still run.",
  stop: "The sandbox did not say that this cell has ended, so this page stopped waiting. The code may still run.",
  over: "The cell does not run any more, but how it ended did not arrive here.",
  unnamed:
    "The sandbox did not answer, so this page stopped waiting. The code may still run.",
};

const keyOf = (scope, person, sandboxId) => [
  "omega-sandbox-code",
  scope,
  person,
  sandboxId,
];

/**
 * The Code runner of one sandbox. The text, the cells and the running cell are
 * kept in the page's memory (never in the browser's storage), so another tab
 * or page of the app doesn't lose them and a running cell goes on filling.
 * They belong to the person who is signed in, and signing out clears them.
 */
export default function useCodeCells(sandbox, { limits = null } = {}) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const scope = useScope();
  const id = sandbox.id;
  const person = personId();
  const key = useMemo(() => keyOf(scope, person, id), [scope, person, id]);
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
  const patchCell = useCallback(
    (cellId, change) =>
      update(({ cells }) => ({
        cells: cells.map((one, index) => {
          if (one.id !== cellId) return one;
          const next = change(one);
          const earlier = cells.slice(index + 1);
          return { ...next, lostVariables: lostVariables(next, earlier) };
        }),
      })),
    [update],
  );
  const cellNow = useCallback(
    (cellId) =>
      queryClient.getQueryData(key)?.cells.find((one) => one.id === cellId),
    [queryClient, key],
  );

  const [stopError, setStopError] = useState(null);
  const cancel = useCallback(
    async ({ id: cellId, execId }) => {
      try {
        await api.cancelExec(id, execId);
      } catch (error) {
        // It has ended meanwhile: there is nothing left to stop.
        if (!isCellLive(cellNow(cellId))) return;
        if (error?.status === 404) {
          setTimeout(() => runs.get(cellId)?.abort("over"), END_WAIT_MS);
          return;
        }
        setStopError(error.message);
        // Without an answer the sandbox may have stopped it all the same.
        const stopAsked = isAnswerLost(error);
        patchCell(cellId, (one) => ({ ...one, stopAsked, stopping: null }));
      }
    },
    [api, cellNow, id, patchCell],
  );
  /** Only the sandbox can say that a cell has stopped, so its answer is awaited. */
  const stop = useCallback(() => {
    const cell = queryClient.getQueryData(key)?.cells.find(isCellLive);
    if (!cell || cell.stopping) return;
    const stopping = Date.now();
    setStopError(null);
    patchCell(cell.id, (one) => ({ ...one, stopAsked: true, stopping }));
    // Nothing to name yet: `run` stops it as soon as the sandbox has named it.
    if (cell.execId) cancel(cell);
    setTimeout(() => {
      const one = cellNow(cell.id);
      if (isCellLive(one) && one.stopping === stopping)
        runs.get(cell.id)?.abort(one.execId ? "stop" : "unnamed");
    }, STOP_WAIT_MS);
  }, [cancel, cellNow, key, patchCell, queryClient]);

  const [, redraw] = useReducer((times) => times + 1, 0);
  const run = useCallback(
    async ({ resume = false, text } = {}) => {
      // What the page shows runs, also when its memory was emptied under it. It
      // is drawn again then: only that shows what is kept from here on.
      const now = queryClient.setQueryData(key, (current = state) => ({
        ...current,
        code: text ?? current.code,
      }));
      redraw();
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
      const silence = silenceWatch(
        () => controller.abort(cellNow(cell.id)?.execId ? "silent" : "unnamed"),
        limit,
      );
      runs.set(cell.id, controller);
      setStopError(null);
      update(({ cells }) => ({
        problem: null,
        restarted: false,
        cells: [cell, ...cells].slice(0, CELLS_KEPT),
      }));
      const patch = (change) => patchCell(cell.id, change);
      // Drawn one by one, many small events would leave no time for a click.
      let waiting = [];
      let timer = null;
      const draw = () => {
        clearTimeout(timer);
        timer = null;
        const events = waiting;
        waiting = [];
        if (events.length > 0)
          patch((one) =>
            events.reduce(
              (now, [name, payload]) => applyCodeEvent(now, name, payload),
              one,
            ),
          );
      };
      const onEvent = (name, payload) => {
        silence.heard();
        waiting.push([name, payload]);
        if (name !== "started") {
          timer ??= setTimeout(draw, DRAW_MS);
          return;
        }
        // Stop needs the name of the run, so this one doesn't wait.
        draw();
        const one = cellNow(cell.id);
        if (one?.stopAsked && one.execId) cancel(one);
      };
      const finish = (answer) => {
        draw();
        patch((one) =>
          finishCell(one, answer, Math.round(performance.now() - started)),
        );
      };
      const timeout = limit ? { timeoutSeconds: limit } : {};
      const options = {
        signal: controller.signal,
        onEvent,
        onAlive: silence.alive,
      };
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
            refused({
              kind: error.status === 403 ? "refused" : "asleep",
              message: resumeErrorText(error),
            });
            return;
          }
          if (cellNow(cell.id)?.stopAsked) {
            refused({
              kind: "other",
              message:
                "You stopped this cell before it ran. The sandbox runs again.",
            });
            return;
          }
          patch((one) => ({ ...one, status: "starting" }));
          // The page's header follows: the sandbox runs again.
          void queryClient.invalidateQueries({
            queryKey: sandboxKeys.one(scope, id),
          });
        }
        let answer = null;
        let fresh = null;
        if (language === "python" && !now.noSession && api.runCode) {
          patch((one) => ({ ...one, kernel: true }));
          silence.asked();
          try {
            answer = await api.runCode(
              id,
              { language: "python", code, ...timeout },
              options,
            );
          } catch (error) {
            if (!keepsNoVariables(error) || !api.exec) throw error;
            fresh = freshReason(error);
            if (hasNoSession(error)) update(() => ({ noSession: true, fresh }));
            patch((one) => ({ ...one, kernel: false }));
          }
        }
        if (!answer) {
          silence.asked();
          answer = await runInNewProcess(
            api,
            id,
            { command: buildExecCommand(language, code), ...timeout },
            options,
          );
        }
        // The sandbox itself is there, so what it said about Python holds.
        if (language === "python" && !now.noSession) update(() => ({ fresh }));
        if (controller.signal.aborted && answer.incomplete)
          answer = {
            incomplete: true,
            gaveUp: true,
            failure: GAVE_UP[controller.signal.reason],
          };
        finish(answer);
      } catch (error) {
        draw();
        const one = cellNow(cell.id);
        // Once it runs, or may run, a cell stays with all that it has shown.
        // Offering it again could do its work twice.
        if (one?.execId || one?.outputs.length > 0 || isAnswerLost(error))
          finish({ incomplete: true, failure: error.message });
        else refused({ ...runProblem(error), error });
      } finally {
        silence.end();
        runs.delete(cell.id);
        void queryClient.invalidateQueries({
          queryKey: sandboxKeys.all(scope),
        });
      }
    },
    [
      api,
      cancel,
      cellNow,
      id,
      key,
      limits,
      patchCell,
      queryClient,
      scope,
      state,
      update,
    ],
  );

  const change = useCallback((patch) => update(() => patch), [update]);

  const [restarting, setRestarting] = useState(false);
  /** Python starts anew; whatever still runs in it stops. */
  const restart = useCallback(async () => {
    const live = queryClient.getQueryData(key)?.cells.find(isCellLive);
    const asked = (restartAsked) =>
      live?.kernel && patchCell(live.id, (one) => ({ ...one, restartAsked }));
    setRestarting(true);
    asked(true);
    try {
      await api.restartCode(id);
      update(() => ({ problem: null, restarted: true }));
      // Its Python is gone, also when nothing says so on a lost connection.
      if (live?.kernel)
        setTimeout(() => runs.get(live.id)?.abort("over"), END_WAIT_MS);
    } catch (error) {
      asked(false);
      update(() => ({ problem: restartProblem(error), restarted: false }));
    } finally {
      setRestarting(false);
    }
  }, [api, id, key, patchCell, queryClient, update]);

  return {
    ...state,
    running,
    restart: api.restartCode ? restart : null,
    restarting,
    run,
    stop,
    stopping: Boolean(running?.stopping),
    stopError: running !== null ? stopError : null,
    change,
    clear: () => update(({ cells }) => ({ cells: cells.filter(isCellLive) })),
  };
}
