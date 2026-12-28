import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { creditsFromApi, rlTrainingUrl } from "./trainingRuns";
import { rlTrainingKeys } from "./keys";

// One run's tabs (rl_ui.py): scenarios/, pass-rules/ and attempts/ filtered by ?run=<run_ref>,
// runs/<run_ref>/logs/, and one attempt with its log. Refs are opaque.

// Scenarios', Attempts' and Logs' first rows per page, the API's own default.
export const PART_ROWS_PER_PAGE = 50;

// last_20 is newest first: 1 passed, 0 failed, null not scored.
const LAST_20 = { 1: "pass", 0: "fail" };

/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiScenarioListApi>} [data] */
export const scenariosFromApi = (data = {}) => ({
  count: data.count ?? 0,
  results: (data.results ?? []).map((row) => ({
    scenarioKey: row.scenario,
    name: row.title ?? row.scenario,
    passed: row.passed ?? 0,
    scored: row.scored ?? 0,
    notScored: row.not_scored ?? 0,
    last20: (row.last_20 ?? []).map((value) => LAST_20[value] ?? "not_scored"),
    mostCommonFailure: row.most_common_failure
      ? {
          rule: row.most_common_failure.rule,
          description:
            row.most_common_failure.what || row.most_common_failure.rule,
          checkSentence: row.most_common_failure.sentence ?? null,
          missed: row.most_common_failure.missed ?? null,
        }
      : null,
  })),
});

/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiPassRuleListApi>} [data] */
export const passRulesFromApi = (data = {}) =>
  (data.results ?? []).map((row) => ({
    ruleId: row.rule,
    name: row.what || row.rule,
    // code | judge
    kind: row.kind,
    checked: row.checked ?? 0,
    passed: row.passed ?? 0,
    passRate: row.pass_rate ?? null,
    commonSentence: row.common_sentence ?? null,
  }));

/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiAttemptListApi>} [data] */
export const attemptsFromApi = (data = {}) => ({
  count: data.count ?? 0,
  results: (data.results ?? []).map((row) => ({
    id: row.attempt_ref,
    number: row.number ?? null,
    scenarioKey: row.scenario,
    scenarioName: row.title ?? row.scenario,
    round: row.round ?? null,
    checkpoint: row.checkpoint ?? null,
    // passed | failed | not_scored | cancelled | running
    result: row.result,
    reward: row.reward ?? null,
    // grading_error | cancelled (or the trainer's cancel reason) | null when scored
    notScoredReason: row.not_scored_reason ?? null,
    // complete | step_limit | grading_error | cancelled | running | not_started
    status: row.status ?? null,
    steps: row.steps ?? null,
    // An unpriced stack sends "0" as well as null: both read Not priced.
    credits: Number(row.credits) ? creditsFromApi(row.credits) : null,
  })),
});

/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiRunLogListApi>} [data] */
export const runLogsFromApi = (data = {}) => ({
  count: data.count ?? 0,
  results: (data.results ?? []).map((row) => ({
    id: row.attempt_ref,
    scenarioName: row.scenario,
    result: row.result,
    errors: row.errors ?? 0,
    finishedAt: row.finished_at ?? null,
  })),
});

// On older attempts a customer line is the speech tool's raw JSON output: keep its `customer` text.
/** @param {string | undefined} text */
const customerText = (text) => {
  if (typeof text !== "string" || !text.trimStart().startsWith("{"))
    return text;
  try {
    const parsed = JSON.parse(text);
    return typeof parsed?.customer === "string" ? parsed.customer : text;
  } catch {
    return text;
  }
};

/** @param {import("src/generated/api-contracts/api.schemas").RlUiAttemptReplayItemApi} item */
export const replayItemFromApi = (item) => {
  if (item.role === "tool") {
    return {
      role: "tool",
      tool: item.tool ?? "",
      // Older attempts send arguments {} and the output as a string.
      arguments: item.arguments ?? {},
      ok: item.ok ?? null,
      output: item.output ?? null,
    };
  }
  return {
    role: item.role,
    text: item.role === "customer" ? customerText(item.text) : item.text ?? "",
  };
};

/** @param {Partial<import("src/generated/api-contracts/api.schemas").RlUiAttemptDetailApi>} [data] */
export const attemptFromApi = (data = {}) => ({
  id: data.attempt_ref,
  // outside_agent | hosted_agent
  kind: data.kind,
  title: data.title ?? data.scenario ?? null,
  round: data.round ?? null,
  checkpoint: data.checkpoint ?? null,
  result: data.result,
  notScoredReason: data.not_scored_reason ?? null,
  rules: (data.rules ?? []).map((rule) => ({
    ruleId: rule.rule,
    name: rule.what || rule.rule,
    // null: the rule wasn't checked on this attempt
    held: rule.held ?? null,
  })),
  replay: (data.replay ?? []).map(replayItemFromApi),
  // Older attempts send none: unknown, so the log is read and its 404 read as no log.
  hasLog: data.has_log ?? null,
});

/** @param {import("src/generated/api-contracts/api.schemas").RlUiAttemptLogApi | null | undefined} data */
export const attemptLogFromApi = (data) =>
  data && {
    lines: (data.lines ?? []).map((line) => ({
      at: line.at ?? null,
      level: line.level,
      text: line.text ?? "",
    })),
    truncated: Boolean(data.truncated),
  };

/**
 * @template Body, Selected
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} runRef
 * @param {"scenarios" | "pass-rules" | "attempts" | "logs"} part
 * @param {string | null | undefined} path
 * @param {object} params
 * @param {(body: Body) => Selected} select
 * @param {boolean} enabled
 */
const useRunPart = (envId, runRef, part, path, params, select, enabled) =>
  useQuery({
    queryKey: rlTrainingKeys.runPart(envId, runRef, part, params),
    queryFn: async ({ signal }) =>
      (await axios.get(path, { params, signal })).data,
    select,
    enabled: Boolean(envId && runRef) && enabled,
    // The last page or filter stays while the next loads; never another run's rows.
    placeholderData: (previous, previousQuery) =>
      previousQuery?.queryKey[2] === envId &&
      previousQuery.queryKey[3] === runRef &&
      previousQuery.queryKey[4] === part
        ? previous
        : undefined,
    meta: { errorHandled: true },
  });

/**
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} runRef
 * @param {{ page?: number, pageSize?: number, enabled?: boolean }} [options]
 */
export const useRunScenarios = (
  envId,
  runRef,
  { page = 1, pageSize = PART_ROWS_PER_PAGE, enabled = true } = {},
) =>
  useRunPart(
    envId,
    runRef,
    "scenarios",
    envId && rlTrainingUrl("scenarios", envId),
    { run: runRef, page, page_size: pageSize },
    scenariosFromApi,
    enabled,
  );

/**
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} runRef
 * @param {{ enabled?: boolean }} [options]
 */
export const useRunPassRules = (envId, runRef, { enabled = true } = {}) =>
  useRunPart(
    envId,
    runRef,
    "pass-rules",
    envId && rlTrainingUrl("passRules", envId),
    { run: runRef },
    passRulesFromApi,
    enabled,
  );

/**
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} runRef
 * @param {{
 *   result?: "passed" | "failed" | "not_scored" | null,
 *   page?: number,
 *   pageSize?: number,
 *   enabled?: boolean,
 * }} [options] `result` null reads all.
 */
export const useRunAttempts = (
  envId,
  runRef,
  {
    result = null,
    page = 1,
    pageSize = PART_ROWS_PER_PAGE,
    enabled = true,
  } = {},
) =>
  useRunPart(
    envId,
    runRef,
    "attempts",
    envId && rlTrainingUrl("attempts", envId),
    {
      run: runRef,
      page,
      page_size: pageSize,
      ...(result && { result }),
    },
    attemptsFromApi,
    enabled,
  );

// The run's attempts that kept a log; each one's lines come from its own log read.
/**
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} runRef
 * @param {{ page?: number, pageSize?: number, enabled?: boolean }} [options]
 */
export const useRunLogs = (
  envId,
  runRef,
  { page = 1, pageSize = PART_ROWS_PER_PAGE, enabled = true } = {},
) =>
  useRunPart(
    envId,
    runRef,
    "logs",
    envId && runRef && rlTrainingUrl("runLogs", envId, runRef),
    { page, page_size: pageSize },
    runLogsFromApi,
    enabled,
  );

/**
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} ref
 * @param {{ enabled?: boolean }} [options]
 */
export const useAttempt = (envId, ref, { enabled = true } = {}) =>
  useQuery({
    queryKey: rlTrainingKeys.attempt(envId, ref),
    queryFn: async ({ signal }) =>
      (await axios.get(rlTrainingUrl("attempt", envId, ref), { signal })).data,
    select: attemptFromApi,
    enabled: Boolean(envId && ref) && enabled,
    meta: { errorHandled: true },
  });

// The axios interceptor rejects with the body plus statusCode, not an Axios error.
/** @param {{ statusCode?: number, error?: string } | null | undefined} error */
const isLogNotKept = (error) =>
  error?.statusCode === 404 && error?.error === "log_not_kept";

// null when no log was kept: a normal state, not an error.
/**
 * @param {string | null | undefined} envId
 * @param {string | null | undefined} ref
 * @param {{ enabled?: boolean }} [options]
 */
export const useAttemptLog = (envId, ref, { enabled = true } = {}) =>
  useQuery({
    queryKey: rlTrainingKeys.attemptLog(envId, ref),
    queryFn: async ({ signal }) => {
      try {
        return (
          await axios.get(rlTrainingUrl("attemptLog", envId, ref), { signal })
        ).data;
      } catch (error) {
        if (isLogNotKept(error)) return null;
        throw error;
      }
    },
    select: attemptLogFromApi,
    enabled: Boolean(envId && ref) && enabled,
    meta: { errorHandled: true },
  });
