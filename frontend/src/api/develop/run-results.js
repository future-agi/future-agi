// Results of runs on a dataset (PRODUCT-SPEC §6.2 R3, R6): the results grid
// and its header summary, one row in full for the result drawer, the ids of
// the filtered set (select all), and adding result rows to a dataset.
import { createElement, useMemo, useState } from "react";
import Button from "@mui/material/Button";
import { create } from "src/utils/zustand";
import { enqueueSnackbar } from "notistack";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { runKindOf } from "src/sections/common/Runs/runKind";
import {
  HTTP_RESEND_COPY,
  isUnknownRequestOutcome,
  newHttpActionKey,
} from "src/sections/common/Runs/httpResendCopy";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { pollIntervalFor } from "src/sections/common/Runs/runStatus";
import {
  ANY_CANDIDATE,
  serializePills,
} from "src/sections/common/Results/filterPills";
import {
  hidesEmpty,
  rowsWithOutput,
  withHideEmpty,
} from "src/sections/common/filters/hideEmpty";
import { fetchReadPages, readEnvelope } from "src/api/develop/runs";
import { withReasons } from "src/api/develop/result-reasons";
import {
  resultsAggOffered,
  resultsShowOffered,
  resultsSortOffered,
} from "src/api/develop/results-shows";

export const runResultsKey = (datasetId) => [
  "develop",
  "run-results",
  datasetId,
];

/** Grid transport page size; fetchReadPages consumes every declared page. */
export const RESULTS_PAGE_SIZE = 1000;

// The page's Average is the read's `mean`: the plain average of the assessed
// values. Every other aggregate goes as the page names it.
const aggParam = (agg) => (agg === "avg" ? "mean" : agg);

// The read's `filter=` words for a movement against the baseline.
const MOVEMENT_STATES = {
  regressed: '"worse"',
  improved: '"better"',
  changed: '["worse", "better"]',
};
const quoted = (value) => JSON.stringify(String(value));

/**
 * The strict `filter=` expression for the view's movement pills (one
 * evaluator worse, better or changed against the baseline, for one run or
 * any candidate), or "" without one. The read does not take a movement as a
 * `filters=` pill.
 */
export function movementExpression(pills) {
  const conditions = (pills ?? [])
    .filter((p) => p?.type === "movement" && MOVEMENT_STATES[p.dir] && p.metric)
    .map((p) => {
      const states = MOVEMENT_STATES[p.dir];
      const field = `vs_baseline.${p.metric}`;
      const test =
        p.dir === "changed"
          ? `in(${field}, ${states})`
          : `eq(${field}, ${states})`;
      return p.run && p.run !== ANY_CANDIDATE && p.run !== "any_run"
        ? `and(eq(run_id, ${quoted(p.run)}), ${test})`
        : test;
    });
  if (!conditions.length) return "";
  return conditions.length === 1
    ? conditions[0]
    : `and(${conditions.join(", ")})`;
}

// The server's limits for one `filter=` expression
// (tracer/services/public_query/expression.py).
export const FILTER_MAX_CHARS = 4096;
export const FILTER_MAX_CONDITIONS = 32;
export const FILTER_MAX_DEPTH = 8;
// Lengths here count UTF-16 units; the server counts characters, so text with
// astral characters (emoji) can be refused slightly early. Harmless.

/**
 * A look at an expression's shape without parsing it: `single` when it is
 * exactly one balanced call (`name(...)`, strings skipped), `conditions`
 * as the calls other than `and(...)`, the way the server counts them, and
 * `depth` as the deepest call nesting (the server's MAX_DEPTH counts it).
 */
const LOGICAL_CALLS = new Set(["and", "or", "not"]);
function expressionShape(text) {
  let depth = 0;
  let closedAt = -1;
  let conditions = 0;
  let maxDepth = 0;
  let inString = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (inString) {
      if (ch === "\\") i += 1;
      else if (ch === '"') inString = false;
    } else if (ch === '"') {
      inString = true;
    } else if (ch === "(") {
      const name = /([A-Za-z_][\w.-]*)\s*$/.exec(text.slice(0, i));
      if (!name) return { single: false, conditions, depth: maxDepth };
      if (!LOGICAL_CALLS.has(name[1])) conditions += 1;
      depth += 1;
      if (depth > maxDepth) maxDepth = depth;
    } else if (ch === ")") {
      depth -= 1;
      if (depth < 0) return { single: false, conditions, depth: maxDepth };
      if (depth === 0 && closedAt < 0) closedAt = i;
    }
  }
  const call = /^[A-Za-z_][\w.-]*\s*\(/.test(text);
  return {
    single: call && !inString && depth === 0 && closedAt === text.length - 1,
    conditions,
    depth: maxDepth,
  };
}

/**
 * The read's one `filter=` expression: the typed expression of the filter
 * bar ANDed with the movement filter of the per-evaluator chips, the typed
 * one first (so a parser position past COMBINED_FILTER_OFFSET is in the
 * typed text), or "" without either. Typed text that is not one balanced
 * call (a bare comma list, a call followed by more text) goes unchanged, so
 * the read refuses it the same way with or without chips.
 */
export function combineFilterExpressions(typed, movement) {
  const own = String(typed ?? "").trim();
  if (!own) return movement || "";
  if (!movement || !expressionShape(own).single) return own;
  return `and(${own}, ${movement})`;
}

/**
 * The refusal the read would give for the combined expression's size, as a
 * message, or "" when it fits. Checked before the read so a typed expression
 * that only fits alone is not applied.
 */
export function filterSizeRefusal(combined) {
  if (combined.length > FILTER_MAX_CHARS)
    return `filter exceeds ${FILTER_MAX_CHARS} characters.`;
  const shape = expressionShape(combined);
  if (shape.conditions > FILTER_MAX_CONDITIONS)
    return `A filter may contain at most ${FILTER_MAX_CONDITIONS} conditions.`;
  if (shape.depth > FILTER_MAX_DEPTH)
    return `Filter nesting exceeds the maximum depth of ${FILTER_MAX_DEPTH}.`;
  return "";
}

/**
 * One small page of the read for an expression, to learn whether the read
 * accepts it (the filter bar asks before applying). The typed text goes
 * alone, without the movement chips.
 */
export function runResultsFilterCheck(datasetId, view) {
  const params = {
    ...runResultsParams({
      ...view,
      pills: (view?.pills ?? []).filter((p) => p?.type !== "movement"),
    }),
    page: 0,
    page_size: 1,
  };
  return {
    queryKey: [...runResultsKey(datasetId), "filter-check", params],
    queryFn: ({ signal }) =>
      axios.get(endpoints.develop.datasetRuns.results(datasetId), {
        params,
        signal,
      }),
    staleTime: 0,
    gcTime: 0,
  };
}

/** Characters the combined expression adds before the typed one: `and(`. */
export const COMBINED_FILTER_OFFSET = "and(".length;

const POSITION = /\bposition (\d+)/;

/**
 * The read's refusal of the `filter=` expression as `{message, position}`
 * (position null when the message names none), or null for any other
 * error. The app's axios rejects with the response body plus `statusCode`;
 * a plain axios error carries it in `response`. With `combined` (the typed
 * expression was ANDed with the movement filter) the position is counted
 * in the typed text.
 */
export function resultsFilterError(error, { combined = false } = {}) {
  if (!error || typeof error !== "object") return null;
  const body = error.response?.data ?? error;
  const status = error.response?.status ?? error.statusCode;
  if (status !== 400 || !body || typeof body !== "object") return null;
  const listed = body.details?.filter;
  const detail = Array.isArray(listed) ? listed[0] : listed;
  let message;
  if (typeof detail === "string" && detail.trim()) message = detail;
  else if (body.attr === "filter" && typeof body.message === "string")
    message = body.message.replace(/^filter:\s*/, "");
  if (!message) return null;
  const found = POSITION.exec(message);
  if (!found) return { message, position: null };
  const position = Math.max(
    0,
    Number(found[1]) - (combined ? COMBINED_FILTER_OFFSET : 0),
  );
  return {
    message: message.replace(POSITION, `position ${position}`),
    position,
  };
}

/**
 * R3 query params from the view state.
 * A `show`, an aggregate or a sort this build's read does not answer
 * (resultsShowOffered, resultsAggOffered, resultsSortOffered) is not sent;
 * Average is sent as `mean`.
 * @param {{runIds: string[], baselineId?: string, pills?: object[],
 *   show?: string, search?: string, sort?: string, agg?: string,
 *   mixVersions?: boolean, filter?: string}} view
 */
export function runResultsParams({
  runIds,
  baselineId,
  pills,
  filter: typed,
  show,
  search,
  sort,
  agg,
  mixVersions,
}) {
  const params = { runs: (runIds ?? []).join(",") };
  // W1-3: deltas across eval versions only when the user opted in.
  if (mixVersions) params.mix_versions = 1;
  if (baselineId) params.baseline = baselineId;
  // `Hide rows with no output` is not a filter the endpoint accepts (it
  // refuses the expression with a 400): it never goes to the server, and
  // the reads below leave those rows out of the rows they load.
  const filters = serializePills(
    withHideEmpty(pills, false).filter((p) => p?.type !== "movement"),
  );
  if (filters) params.filters = filters;
  const filter = combineFilterExpressions(typed, movementExpression(pills));
  if (filter) params.filter = filter;
  if (show && show !== "all" && resultsShowOffered(show)) params.show = show;
  if (search) params.search = search;
  if (sort && sort !== "order" && resultsSortOffered(sort)) params.sort = sort;
  if (agg && resultsAggOffered(agg)) params.agg = aggParam(agg);
  return params;
}

/**
 * R3 complete bounded population plus its full-scope summary. Polls while a
 * run in view is active (pollIntervalFor: stops on every terminal status).
 * `data` = `{total, rows, summary}`. With `Hide rows with no output` on,
 * the loaded rows (every page of the view) keep only those where a run in
 * view has an output, and `total` counts them.
 */
/**
 * The grid read of a view (key and fetch), shared by useRunResults and the
 * filter bar, which asks the read for an expression before applying it: an
 * accepted answer is already in the cache when the page reads it.
 */
export function runResultsGridQuery(datasetId, view) {
  const params = {
    ...runResultsParams(view),
    page: 0,
    page_size: RESULTS_PAGE_SIZE,
  };
  return {
    queryKey: [...runResultsKey(datasetId), "grid", params],
    queryFn: ({ signal }) =>
      fetchReadPages(endpoints.develop.datasetRuns.results(datasetId), params, {
        collection: "rows",
        signal,
      }),
  };
}

export function useRunResults(datasetId, view, options = {}) {
  const { enabled = true, ...rest } = options;
  const hideEmpty = hidesEmpty(view.pills);
  const inView = (view.runIds ?? []).join(",");
  const select = useMemo(
    () =>
      hideEmpty
        ? (res) =>
            rowsWithOutput(readEnvelope(res), inView ? inView.split(",") : [])
        : readEnvelope,
    [hideEmpty, inView],
  );
  return useQuery({
    ...runResultsGridQuery(datasetId, view),
    select,
    enabled: Boolean(datasetId) && view.runIds?.length > 0 && enabled,
    refetchInterval: (query) =>
      pollIntervalFor(query.state.data?.data?.result?.summary?.runs ?? []),
    ...rest,
  });
}

/**
 * R3 one row in full (`example_id`, `full=true`) for the result drawer:
 * untruncated outputs, `trials_detail`, `neighbors` in the view's order.
 */
export function useResultRow(datasetId, view, exampleId, options = {}) {
  const { enabled = true, ...rest } = options;
  const params = {
    ...runResultsParams(view),
    example_id: exampleId,
    full: true,
  };
  return useQuery({
    queryKey: [...runResultsKey(datasetId), "row", params],
    queryFn: ({ signal }) =>
      axios.get(endpoints.develop.datasetRuns.results(datasetId), {
        params,
        signal,
      }),
    select: (res) => {
      const result = readEnvelope(res);
      if (
        result.rows?.length !== 1 ||
        result.rows[0].example_id !== exampleId
      ) {
        throw new Error("The requested result row is unavailable.");
      }
      return withReasons(result.rows[0]);
    },
    enabled:
      Boolean(datasetId && exampleId) && view.runIds?.length > 0 && enabled,
    ...rest,
  });
}

/**
 * R3 `ids_only=true`: every example id of the filtered set, in order. With
 * `Hide rows with no output` on, the rows are read instead (an id alone
 * does not say whether the row has an output) and those with none left out.
 */
export async function fetchResultIds(datasetId, view) {
  if (hidesEmpty(view?.pills)) {
    const read = await fetchReadPages(
      endpoints.develop.datasetRuns.results(datasetId),
      { ...runResultsParams(view), page_size: RESULTS_PAGE_SIZE },
      { collection: "rows" },
    );
    return rowsWithOutput(readEnvelope(read), view.runIds).rows.map(
      (row) => row.example_id,
    );
  }
  const res = await fetchReadPages(
    endpoints.develop.datasetRuns.results(datasetId),
    { ...runResultsParams(view), ids_only: true, page_size: RESULTS_PAGE_SIZE },
    { collection: "example_ids" },
  );
  return readEnvelope(res).example_ids;
}

/**
 * R6 · POST datasets/{target | new}/rows/from-results/ (copy result rows into
 * another or a new dataset). mutate({targetId, ...body}); `targetId` is the
 * dataset id or `new` and never goes in the body. 200 = every row added,
 * 207 = some added (the rest in `result.failures`), 422 = none added.
 * Never retried on its own: a repeated request can add the rows twice. The
 * caller says every failure itself (no global error toast). With no answer
 * (no `statusCode` on the client's rejection) or a server failure, the rows
 * or a new dataset may exist, so the dataset lists are read again.
 */
export function useAddResultsToDataset(targetDatasetId, options = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ targetId, ...body }) =>
      axios.post(
        endpoints.develop.datasetRows.fromResults(targetId ?? targetDatasetId),
        body,
      ),
    ...options,
    retry: false,
    meta: { ...options.meta, errorHandled: true },
    onSuccess: (res, vars, ctx) => {
      queryClient.invalidateQueries({ queryKey: ["develop"] });
      queryClient.invalidateQueries({ queryKey: ["datasets"] });
      options.onSuccess?.(res, vars, ctx);
    },
    onError: (error, ...rest) => {
      const status = Number(error?.statusCode ?? error?.response?.status);
      if (!Number.isInteger(status) || status >= 500) {
        queryClient.invalidateQueries({ queryKey: ["develop"] });
        queryClient.invalidateQueries({ queryKey: ["datasets"] });
      }
      options.onError?.(error, ...rest);
    },
  });
}

const isHttpCell = ({ run }) =>
  run?.source === "http" || runKindOf(run) === "http";
// Registered for logout reset; never mutate the initial Map or restore a detached entry.
const useRerunActions = create(() => ({ actions: new Map() }));
const setRerunAction = (datasetId, action) =>
  useRerunActions.setState(({ actions }) => {
    const next = new Map(actions);
    if (action) next.set(datasetId, action);
    else next.delete(datasetId);
    return { actions: next };
  });

/** Canonical selected cells; an HTTP action requires explicit consent and a key. */
export async function rerunResultCells(cells, action = {}) {
  if (
    cells.some(isHttpCell) &&
    (action.acknowledged !== true || !action.key?.trim())
  )
    throw new Error(
      "HTTP reruns require acknowledgement and an idempotency key.",
    );
  const groups = new Map();
  cells.forEach(({ run, exampleId }) => {
    if (!run?.experiment_id || !run.output_column_id) return;
    const http = isHttpCell({ run });
    const id = JSON.stringify([run.experiment_id, http]);
    if (!groups.has(id))
      groups.set(id, { experimentId: run.experiment_id, http, cells: [] });
    groups.get(id).cells.push({
      column_id: run.output_column_id,
      run_id: run.run_id,
      example_id: exampleId,
    });
  });
  action.settled ??= new Set();
  action.errors ??= new Map();
  action.results ??= new Map();
  await Promise.allSettled(
    [...groups].map(async ([id, group]) => {
      if (action.settled.has(id)) return;
      try {
        const url = endpoints.develop.experiment.reRunExperimentCell(
          group.experimentId,
        );
        const response = await (group.http
          ? axios.post(
              url,
              {
                cells: group.cells,
                failed_only: false,
                acknowledge_http_side_effects: true,
              },
              { headers: { "Idempotency-Key": action.key } },
            )
          : axios.post(url, { cells: group.cells, failed_only: true }));
        action.results.set(id, response);
        action.errors.delete(id);
        action.settled.add(id);
      } catch (error) {
        action.errors.set(id, error);
        const unknown = isUnknownRequestOutcome(error);
        if (!unknown || !group.http) action.settled.add(id);
        if (unknown && !group.http) action.blocked = true;
      }
    }),
  );
  action.recoverable = [...groups.keys()].some((id) => !action.settled.has(id));
  if (action.errors.size)
    throw cells.some(isHttpCell)
      ? new AggregateError(
          [...action.errors.values()],
          "Some selected reruns could not be confirmed. Check the results.",
        )
      : action.errors.values().next().value;
  return [...groups.keys()].map((id) => action.results.get(id));
}

/** request([{run, exampleId}]) opens HTTP confirmation; prompt calls stay immediate. */
export function useRerunResultCells(datasetId, options = {}) {
  const queryClient = useQueryClient();
  const action = useRerunActions((state) => state.actions).get(datasetId);
  const current = () => useRerunActions.getState().actions.get(datasetId);
  const isCurrent = (cells) =>
    !cells.some(isHttpCell) || current()?.cells === cells;
  const [open, setOpen] = useState(null);
  const mutation = useMutation({
    mutationFn: (cells) =>
      rerunResultCells(
        cells,
        current()?.cells === cells ? current() : undefined,
      ),
    ...options,
    ...(action ? { retry: false } : {}),
    onMutate: (cells, ...args) =>
      isCurrent(cells) ? options.onMutate?.(cells, ...args) : undefined,
    onSettled: (res, error, cells, ...args) => {
      if (isCurrent(cells))
        return options.onSettled?.(res, error, cells, ...args);
    },
    onError: (error, cells, ...args) => {
      if (!isCurrent(cells)) return;
      const held = current()?.cells === cells ? current() : null;
      if (held) {
        [runResultsKey(datasetId), ["experiment"]].forEach((queryKey) =>
          queryClient.invalidateQueries({ queryKey }),
        );
        const errors = held.errors ?? new Map([["submission", error]]);
        const reasons = [...errors.values()].map((failure) =>
          getSafeActionErrorMessage(
            failure,
            "Could not confirm this rerun. Check the results.",
            { allowPermissionDenied: true },
          ),
        );
        enqueueSnackbar(
          `${held.results?.size ?? 0} groups confirmed; ${errors.size} unconfirmed. ${[...new Set(reasons)].join(" ")}`,
          { variant: "error" },
        );
      }
      options.onError?.(error, cells, ...args);
    },
    onSuccess: (res, vars, ctx) => {
      if (!isCurrent(vars)) return;
      queryClient.invalidateQueries({ queryKey: runResultsKey(datasetId) });
      queryClient.invalidateQueries({ queryKey: ["experiment"] });
      options.onSuccess?.(res, vars, ctx);
    },
  });
  const request = (cells) => {
    if (current()) return setOpen(current());
    if (!cells.some(isHttpCell)) return mutation.mutate(cells);
    const next = {
      cells: Object.freeze(
        cells.map(({ run, exampleId }) =>
          Object.freeze({
            exampleId,
            run: Object.freeze({
              run_id: run?.run_id,
              experiment_id: run?.experiment_id,
              output_column_id: run?.output_column_id,
              source: isHttpCell({ run }) ? "http" : "native",
            }),
          }),
        ),
      ),
    };
    setRerunAction(datasetId, next);
    setOpen(next);
  };
  const send = async () => {
    if (
      !action ||
      current() !== action ||
      action.busy ||
      (action.key && !action.recoverable)
    )
      return;
    action.busy = true;
    setRerunAction(datasetId, action);
    action.key ??= newHttpActionKey();
    action.acknowledged = true;
    try {
      await mutation.mutateAsync(action.cells);
    } catch {
      // Mutation callbacks report failures; retain unknown outcomes for manual recovery.
    } finally {
      if (current() === action) {
        action.busy = false;
        setRerunAction(
          datasetId,
          action.recoverable || action.blocked ? action : null,
        );
        setOpen(current() ?? null);
      }
    }
  };
  const confirmProps =
    action && open === action
      ? {
          open: true,
          title: "Send selected rows again?",
          closeDisabled: Boolean(action.busy),
          onClose: () => {
            if (current() !== action || action.busy) return;
            if (!action.key) setRerunAction(datasetId, null);
            setOpen(null);
          },
          content: action.key
            ? `${HTTP_RESEND_COPY.checkAgainHelp}${action.blocked ? " Some unkeyed runs have unknown outcomes and will not be sent again. Check their results." : ""}`
            : HTTP_RESEND_COPY.priorEffectMany,
          action: createElement(
            Button,
            {
              variant: "contained",
              onClick: send,
              disabled: Boolean(
                action.busy || (action.key && !action.recoverable),
              ),
            },
            action.key
              ? HTTP_RESEND_COPY.checkAgain
              : HTTP_RESEND_COPY.cellConfirm,
          ),
        }
      : null;
  return { ...mutation, request, confirmProps };
}

/**
 * Re-score one eval on the runs in view: POST experiments/v2/{id}/rerun-cells/
 * `{user_eval_metric_ids:[…]}` per experiment. mutate({runs, def}) where
 * `def.uem_ids` maps run id -> user eval metric id.
 */
export function useRescoreEval(datasetId, options = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ runs, def }) => {
      const byExperiment = new Map();
      runs.forEach((run) => {
        const uem = def?.uem_ids?.[run.run_id];
        if (!uem || !run.experiment_id) return;
        if (!byExperiment.has(run.experiment_id))
          byExperiment.set(run.experiment_id, new Set());
        byExperiment.get(run.experiment_id).add(uem);
      });
      return Promise.all(
        [...byExperiment.entries()].map(([experimentId, ids]) =>
          axios.post(
            endpoints.develop.experiment.reRunExperimentCell(experimentId),
            { user_eval_metric_ids: [...ids] },
          ),
        ),
      );
    },
    ...options,
    onSuccess: (res, vars, ctx) => {
      queryClient.invalidateQueries({ queryKey: runResultsKey(datasetId) });
      options.onSuccess?.(res, vars, ctx);
    },
  });
}
