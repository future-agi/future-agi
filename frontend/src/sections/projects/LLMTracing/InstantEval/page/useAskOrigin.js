import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { splitParam } from "./askOrigin";
import { askRunKeys } from "./useAskRun";

// What a run's origin adds to its page, read once the run has settled: the
// split by version a change explanation asked for (the summary with its
// `split`), and Topics' own resolution rate beside a "did it resolve?"
// sample (GET /tracer/topics/rate/).

const result = (response) => response?.data?.result ?? null;
const Z95 = 1.96;

/**
 * The run's answers split as its origin asks (`{by, value, at, available,
 * with, without}`), read when the run is done; null while it isn't, without
 * a split, or when it can't be read.
 */
export function useAskSplit({ projectId, taskId, tz, origin, done }) {
  const split = splitParam(origin);
  const on = Boolean(projectId && taskId && split && done);
  const query = useQuery({
    // One of the run's reads, so a deleted run's leaves the cache with the
    // rest (runQueryFilter). A run with nothing to split keeps no entry of
    // its own, which a page still showing it would only write back.
    queryKey: on
      ? askRunKeys.split(projectId, taskId, tz, split)
      : askRunKeys.split(),
    enabled: on,
    queryFn: async ({ signal }) => {
      const url = endpoints.project.instantEvalSummary();
      const response = await axios.get(url, {
        params: { project_id: projectId, eval_task_id: taskId, tz, split },
        signal,
      });
      return result(response)?.split ?? null;
    },
    staleTime: 5 * 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
  return query.data || null;
}

/**
 * Topics' resolution rate over the run's window (and its topic, when it
 * asked about one): `{value, n, margin95}` or null. Read only for a sample
 * of a "did it resolve?" question once it is done; a project without
 * Topics answers 404, which reads as nothing to compare.
 */
export function useTopicsResolution({
  projectId,
  origin,
  window,
  topic,
  enabled,
}) {
  const on =
    Boolean(projectId) &&
    enabled &&
    origin?.check === "resolution" &&
    Array.isArray(window) &&
    window.length === 2;
  const query = useQuery({
    queryKey: [
      "ask-topics-resolution",
      projectId,
      window?.[0],
      window?.[1],
      topic?.topic_id || null,
    ],
    enabled: on,
    queryFn: async ({ signal }) => {
      const response = await axios.get(apiPath("/tracer/topics/rate/"), {
        params: {
          project_id: projectId,
          // Resolved, or handed to a person the user asked for: what Ask's
          // own Yes to "did it resolve?" counts.
          measure: "ask_resolution",
          start: window[0],
          end: window[1],
          ...(topic?.topic_id
            ? { lens: topic.lens, topic_id: topic.topic_id }
            : {}),
        },
        signal,
      });
      return result(response);
    },
    staleTime: 5 * 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
  const rate = query.data;
  return rate && Number.isFinite(rate.value) && rate.n > 0 ? rate : null;
}

/**
 * The topic Topics put a session (or trace) in, in its "What users want"
 * lens: `{lens, topic_id, name}`, or null for one Topics hasn't read, one in
 * Other, or a project without Topics (the lookup answers 404 or 409).
 */
export function useRowTopic({ projectId, rowId, enabled }) {
  const query = useQuery({
    queryKey: ["ask-row-topic", projectId, rowId],
    enabled: Boolean(projectId && rowId) && enabled,
    queryFn: async ({ signal }) => {
      const response = await axios.post(
        apiPath("/tracer/topics/assignments/lookup/"),
        { project_id: projectId, unit_ids: [rowId], lenses: ["want"] },
        { signal },
      );
      const entries = result(response)?.topics?.[rowId] || [];
      return entries.find((entry) => entry?.topic_id) || null;
    },
    staleTime: 5 * 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
  return query.data || null;
}

/**
 * How a sample's Yes share stands against Topics' rate: the gap counts only
 * beyond the sample's own 95% margin. `{differs, yes, topics, margin}` (as
 * fractions, the margin in points), or null without both numbers.
 */
export function agreement({ yes, answered, topics }) {
  if (!Number.isFinite(topics) || !answered) return null;
  const share = yes / answered;
  const margin = Z95 * Math.sqrt((share * (1 - share)) / answered) * 100;
  const gap = Math.abs(share - topics) * 100;
  return { differs: gap > margin, yes: share, topics, margin };
}
