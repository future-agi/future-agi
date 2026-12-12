import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import axios, { endpoints } from "src/utils/axios";
import {
  historyRun,
  isLiveRun,
} from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";
import { answerText } from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";
import {
  ANSWER_TYPES,
  YES_NO_LABELS,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import { answeredSplit } from "src/sections/projects/LLMTracing/InstantEval/page/askFilter";
import {
  ASK_RUN_PARAM,
  ASK_UNIT_PARAM,
} from "src/sections/projects/LLMTracing/InstantEval/page/askLinks";
import {
  displayQuestions,
  isNotFound,
  retryServerErrors,
} from "src/sections/projects/LLMTracing/InstantEval/page/useAskRun";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

// The latest questions asked in each Observe project the viewer can open,
// for the Ask tab's "pick a project" page. The server lists each project's
// newest questions, one run each, the projects with the newest runs first.
//
// Imported with its extension, as is the card beside it (RecentQuestions.jsx):
// the two names differ only in case.

export const RECENT_QUESTIONS_KEY = ["instant-eval-recent"];
// The questions listed for each project.
export const RECENT_PER_PROJECT = 2;
// How often the list is read again while one of its runs is being answered.
const RECENT_LIVE_MS = 5000;

/**
 * A row of the recent questions endpoint as History reads a run, with its
 * project. The row says how its first question is answered and every label
 * it was given, so that question reads as its run's page shows it.
 */
export function recentRun(row) {
  const [configId] = row.config_ids || [];
  const first =
    configId && row.answer_type
      ? {
          [configId]: {
            configId,
            question: row.questions?.[0] || "",
            answerType:
              row.answer_type === ANSWER_TYPES.CATEGORY
                ? ANSWER_TYPES.CATEGORY
                : ANSWER_TYPES.YES_NO,
            labels: row.labels || [],
            definitions: {},
          },
        }
      : {};
  return {
    ...historyRun(row, first),
    projectId: row.project_id,
    projectName: row.project_name || "",
  };
}

/** The run's first question, as its header shows it. */
export const recentQuestionText = (run) =>
  displayQuestions(run.items.map((item) => item.question))[0] || "";

/**
 * The first question's answer: "62% Yes · 1,204" (the share of the rows it
 * answered, and how many), "4 labels · 1,204" for a category question, or
 * "1,204 so far" while the run is still being answered. Each count is that
 * question's own answers, not the rows every question has settled.
 */
export function recentAnswer(run) {
  const item = run.items[0];
  if (!item) return "";
  const split = answeredSplit(item, run.counts[item.configId]);
  const count = split.answered.toLocaleString();
  if (isLiveRun(run)) return `${count} so far`;
  if (!split.answered) return "No answers";
  if (item.answerType === ANSWER_TYPES.CATEGORY) {
    // With no saved labels, the labels it answered with.
    const labels = item.labels.length || split.labels.length;
    return `${labels} ${labels === 1 ? "label" : "labels"} · ${count}`;
  }
  const [lead = YES_NO_LABELS[0]] = item.labels;
  const share = split.labels.find((entry) => entry.label === lead)?.share || 0;
  return `${Math.round(share * 100)}% ${answerText(lead)} · ${count}`;
}

/** The run on its project's hub Ask tab. */
export function recentRunLink(run) {
  const params = new URLSearchParams({ [ASK_RUN_PARAM]: run.taskId });
  if (run.unit) params.set(ASK_UNIT_PARAM, run.unit);
  return `${hubPath(run.projectId, HUB_TABS.ASK)}?${params.toString()}`;
}

// Instant eval is no longer on the organization's plan or licence.
const isEntitlementDenied = (error) =>
  Number(error?.statusCode ?? error?.response?.status) === 402;

async function readRecent({ signal }, queryClient) {
  try {
    const response = await axios.get(endpoints.project.instantEvalRecent(), {
      params: { per_project: RECENT_PER_PROJECT },
      signal,
    });
    return { off: false, runs: response?.data?.result?.runs || [] };
  } catch (error) {
    // Answers, not failures, so neither is retried. A 402 drops the rows
    // read before (and with them the polling of a live one) and has the
    // capability answer read again; a 404 is the list off for this
    // organization. The card stays away while either is read again.
    if (isEntitlementDenied(error)) {
      queryClient.invalidateQueries({ queryKey: CAPABILITIES_QUERY_KEY });
      return { off: true, runs: [] };
    }
    if (isNotFound(error)) return { off: true, runs: [] };
    throw error;
  }
}

/**
 * `{ runs, isLoading, isError, hidden, refetch }`. `isLoading` holds until
 * the first answer, including while the read is disabled; `isError` is a
 * failed first read (a failed re-read keeps the rows). `hidden` is the
 * server saying the list is off for this organization (404), or that
 * Instant eval no longer is (402): the card goes away rather than offering
 * a retry.
 */
export function useRecentQuestions({ enabled = true } = {}) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: RECENT_QUESTIONS_KEY,
    enabled,
    queryFn: (context) => readRecent(context, queryClient),
    select: (data) => ({ off: data.off, runs: data.runs.map(recentRun) }),
    staleTime: 30_000,
    // A run still being answered is read again, so its count moves.
    refetchInterval: (current) =>
      current.state.data?.runs?.some(isLiveRun) ? RECENT_LIVE_MS : false,
    retry: retryServerErrors,
    // The card says what went wrong; a toast would say it again.
    meta: { errorHandled: true },
  });
  return {
    runs: query.data?.runs || [],
    isLoading: query.isPending,
    isError: query.isError && !query.data,
    hidden: Boolean(query.data?.off),
    refetch: query.refetch,
  };
}
