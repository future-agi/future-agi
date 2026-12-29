import { enqueueSnackbar } from "notistack";
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";
import {
  ENVIRONMENT_LIST_STALE_TIME_MS,
  ENVIRONMENT_UPDATE_RESOURCE,
  useEnvironmentStatusSocket,
} from "src/hooks/useEnvironmentStatusSocket";

// The limits the run page holds an ask to: up to 5 questions, up
// to 8 categories a question, up to 500 calls an ask. The backend refuses past
// its own limits anyway; these let the page say so before sending.
export const MAX_ASK_CALLS = 500;
export const MAX_ASK_QUESTIONS = 5;
export const MAX_ASK_CATEGORIES = 8;
// An ask gives at most this many answers: its calls times its questions.
export const MAX_ASK_ANSWERS = 1000;

// An ask with answers still to land is read again this often.
export const RUNNING_POLL_MS = 5000;

export const runAsksKey = (executionId) => ["simulation-run-asks", executionId];
export const runAskKey = (executionId, askId) => [
  ...runAsksKey(executionId),
  askId,
];

/**
 * True while an ask still has answers to land: it is answering, or it stopped
 * with claimed rows still pending. A stop leaves the rows already being answered
 * to finish, so the page reads until `pending` (on the summary and the detail)
 * is 0, not until the status leaves running.
 */
export const stillLanding = (ask) =>
  ask?.status === "running" || (ask?.pending ?? 0) > 0;

/** How often one ask's detail is read again: while it has answers to land. */
export const askPollInterval = (ask) =>
  stillLanding(ask) ? RUNNING_POLL_MS : false;

/** How often the list is read again: while any shown ask has answers to land. */
export const asksPollInterval = (data) =>
  data?.pages?.some((page) => page.results.some(stillLanding))
    ? RUNNING_POLL_MS
    : false;

// The page shows a failure where it happened, so the app-wide toast stays quiet.
const QUIET = { errorHandled: true };

/**
 * This run's asks, newest first, a page (20) at a time: `fetchNextPage` reads
 * the older ones. While any shown ask has answers to land, the shown pages are
 * read again.
 */
export function useRunAsks(executionId, { enabled = true } = {}) {
  const queryClient = useQueryClient();
  const isEnabled = !!executionId && enabled;
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.RUN_ASK &&
      event.test_execution_id === String(executionId),
    onInvalidate: () => {
      queryClient.invalidateQueries({ queryKey: runAsksKey(executionId) });
    },
  });

  return useInfiniteQuery({
    queryKey: runAsksKey(executionId),
    queryFn: ({ pageParam, signal }) =>
      axios
        .get(endpoints.runResultsV3.asks(executionId), {
          signal,
          params: { page: pageParam },
        })
        .then((response) => response.data),
    initialPageParam: 1,
    getNextPageParam: (last) =>
      last.current_page < last.total_pages ? last.current_page + 1 : undefined,
    enabled: isEnabled,
    staleTime: ENVIRONMENT_LIST_STALE_TIME_MS,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: asksPollInterval(query.state.data) !== false,
        baseMs: RUNNING_POLL_MS,
      }),
    meta: QUIET,
  });
}

/** One ask: its counts per question and a row per call and question. */
export function useRunAsk(executionId, askId) {
  const queryClient = useQueryClient();
  const isEnabled = !!executionId && !!askId;
  const { fallbackRefetchInterval } = useEnvironmentStatusSocket({
    enabled: isEnabled,
    matches: (event) =>
      event.resource === ENVIRONMENT_UPDATE_RESOURCE.RUN_ASK &&
      (event.ask_id === String(askId) ||
        event.test_execution_id === String(executionId)),
    onInvalidate: () => {
      queryClient.invalidateQueries({
        queryKey: runAskKey(executionId, askId),
      });
    },
  });

  return useQuery({
    queryKey: runAskKey(executionId, askId),
    queryFn: ({ signal }) =>
      axios
        .get(endpoints.runResultsV3.askDetail(executionId, askId), { signal })
        .then((response) => response.data),
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      fallbackRefetchInterval(query, {
        active: askPollInterval(query.state.data) !== false,
        baseMs: RUNNING_POLL_MS,
      }),
    meta: QUIET,
  });
}

/**
 * The request body for a check or a launch.
 * `selection` is `{ kind: "runs" }` or `{ kind: "calls", callIds }`, with an
 * optional `note` naming it ("Failed trials"). Each question is
 * `{ question, answerType, labels, descriptions, kinds }`.
 */
export function askBody(selection, questions) {
  return {
    selection: {
      kind: selection.kind,
      ...(selection.kind === "calls" ? { call_ids: selection.callIds } : {}),
      ...(selection.note ? { note: selection.note } : {}),
    },
    questions: questions.map((one) => ({
      question: one.question.trim(),
      answer_type: one.answerType,
      ...(one.answerType === "category"
        ? {
            labels: one.labels,
            ...(one.descriptions && Object.keys(one.descriptions).length
              ? { descriptions: one.descriptions }
              : {}),
          }
        : {}),
      kinds: one.kinds,
    })),
  };
}

/** What an ask would read and cost, and whether it could launch. Writes nothing. */
export const checkAsk = (executionId, body) =>
  axios
    .post(endpoints.runResultsV3.askCheck(executionId), body)
    .then((response) => response.data);

// The check's digest of each question, or null unless it gave one for all.
const digestsOf = (check) => {
  const questions = Array.isArray(check.questions) ? check.questions : [];
  const digests = questions.map((one) => one?.fingerprint);
  const complete = digests.every((one) => typeof one === "string" && one);
  return digests.length && complete ? digests : null;
};

/**
 * The launch request: the check's body, what the person saw on the check, and
 * the check's launch key. A question priced by use has no price before it runs,
 * so an ask with one is also held to the number of answers the check showed.
 */
export const launchBodyOf = (body, check) => {
  // One of the run's own evals can be edited between check and launch, so the
  // server takes the launch only with the digests the check gave.
  const ownEval = body.questions?.some(
    (one) => one.configured_eval?.eval_config_id,
  );
  const fingerprints = ownEval ? digestsOf(check) : null;
  return {
    ...body,
    accepted: {
      requested: check.requested,
      credits_estimate: check.credits_estimate ?? null,
      ...(check.priced_by_use?.length ? { answers: check.answers } : {}),
      ...(fingerprints ? { fingerprints } : {}),
    },
    launch_key: check.launchKey,
  };
};

/**
 * Launches the ask the person accepted. `check` is the check they saw: the
 * backend refuses when the calls or the cost changed since. Its `launchKey`
 * makes a repeat of this launch return the ask it started.
 */
export const launchAsk = (executionId, body, check) =>
  axios
    .post(endpoints.runResultsV3.asks(executionId), launchBodyOf(body, check))
    .then((response) => response.data);

/**
 * Stops a running ask: calls not yet picked up are left unread, answers that
 * landed are kept. Returns the ask's detail as it stands.
 */
export const stopAsk = (executionId, askId) =>
  axios
    .post(endpoints.runResultsV3.askStop(executionId, askId))
    .then((response) => response.data);

/** Stops one of the run's asks by id, and says so when it can't. */
export function useStopAsk(executionId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (askId) => stopAsk(executionId, askId),
    networkMode: "always",
    onSuccess: (stopped, askId) => {
      if (stopped?.id)
        queryClient.setQueryData(runAskKey(executionId, askId), stopped);
      queryClient.invalidateQueries({ queryKey: runAsksKey(executionId) });
    },
    onError: (failure) =>
      enqueueSnackbar(failure?.message || "Couldn't stop answering", {
        variant: "error",
      }),
    meta: QUIET,
  });
}
