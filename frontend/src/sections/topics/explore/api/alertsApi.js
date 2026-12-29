import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { invalidateTopics, topicsKeys } from "./topicsKeys";

// M18: topic alerts (E39–E42). Each alert is one condition on one topic, or
// on the whole project for drops, growth and new topics, and it is listed
// under Observe › Alerts too. Thresholds: measure kinds are fractions (0.85
// = 85%), volume_jump a percent (50 = +50% in a day), new_topic 0.

export const ALERT_KINDS = Object.freeze({
  measure_below: { label: "Drops below", unit: "fraction" },
  measure_above: { label: "Back above", unit: "fraction" },
  measure_drop_points: { label: "Drops by", unit: "fraction" },
  volume_jump: { label: "Grows more than", unit: "percent" },
  new_topic: { label: "New topic", unit: "percent" },
});

const result = (response) => response?.data?.result ?? null;

/** GET /tracer/topics/alerts/: `{alerts: [AlertRow]}`. */
export async function fetchTopicAlerts(pid, topicId, signal) {
  const response = await axios.get(apiPath("/tracer/topics/alerts/"), {
    params: { project_id: pid, ...(topicId ? { topic_id: topicId } : {}) },
    signal,
  });
  return result(response) ?? { alerts: [] };
}

/** POST /tracer/topics/alerts/: `{alert}`. */
export async function createTopicAlert(body) {
  const response = await axios.post(apiPath("/tracer/topics/alerts/"), body);
  return result(response);
}

/** PATCH /tracer/topics/alerts/{alert_id}/: `{alert}`. */
export async function updateTopicAlert(alertId, body) {
  const response = await axios.patch(
    apiPath("/tracer/topics/alerts/{alert_id}/", { alert_id: alertId }),
    body,
  );
  return result(response);
}

/** DELETE /tracer/topics/alerts/{alert_id}/: `{deleted: true}`. */
export async function deleteTopicAlert(alertId) {
  const response = await axios.delete(
    apiPath("/tracer/topics/alerts/{alert_id}/", { alert_id: alertId }),
  );
  return result(response);
}

// The fields E40 and E41 read; anything else a caller spreads in is dropped.
const CREATE_FIELDS = [
  "project_id",
  "topic_id",
  "lens",
  "kind",
  "measure",
  "threshold",
  "slack_webhook_url",
  "emails",
  "name",
];
const UPDATE_FIELDS = [
  "threshold",
  "is_mute",
  "slack_webhook_url",
  "emails",
  "kind",
];

const pick = (source, keys) =>
  keys.reduce((out, key) => {
    if (source && source[key] !== undefined) out[key] = source[key];
    return out;
  }, {});

/**
 * The call a save makes from its variables: `{alertId, body}` (callers may
 * also spread the body's fields flat, or say `alert_id`). No id creates.
 */
export function saveCall(variables) {
  const vars = variables ?? {};
  const alertId = vars.alertId ?? vars.alert_id ?? null;
  const source = { ...vars, ...(vars.body ?? {}) };
  if (alertId) return { alertId, body: pick(source, UPDATE_FIELDS) };
  return { alertId: null, body: pick(source, CREATE_FIELDS) };
}

/** The alert id a delete names: a bare id, or `{alertId}` / `{alert_id}`. */
export const deleteId = (variables) =>
  typeof variables === "string"
    ? variables
    : variables?.alertId ?? variables?.alert_id ?? null;

const projectOf = (variables) =>
  typeof variables === "string"
    ? null
    : variables?.project_id ??
      variables?.body?.project_id ??
      variables?.projectId ??
      null;

/**
 * Refreshes the alert lists, then every Topics read of the project (E10's
 * `alert` among them). Without a project, every project's alert lists.
 */
export function refreshAlerts(queryClient, pid) {
  if (!pid) {
    return queryClient.invalidateQueries({
      predicate: (query) =>
        Array.isArray(query.queryKey) &&
        query.queryKey[0] === topicsKeys.all[0] &&
        query.queryKey[2] === "alerts",
    });
  }
  queryClient.invalidateQueries({
    queryKey: topicsKeys.alerts(pid, null).slice(0, 3),
  });
  return invalidateTopics(queryClient, pid);
}

/** E39: the project's topic alerts, or one topic's. */
export function useTopicAlerts(pid, topicId, { enabled = true } = {}) {
  return useQuery({
    queryKey: topicsKeys.alerts(pid, topicId ?? null),
    queryFn: ({ signal }) => fetchTopicAlerts(pid, topicId, signal),
    enabled: Boolean(pid) && enabled !== false,
    staleTime: 30_000,
    // An alert is muted, changed and removed in Alerts too: a page somebody
    // comes back to looks again however soon that is.
    refetchOnMount: "always",
    meta: { errorHandled: true },
  });
}

/**
 * GET /tracer/topics/alerts/level/: what an alert on the topic would judge if
 * it was saved now, `{value, level: {judged, units, needed, days}}`. `value`
 * is null where there are too few units to judge. A count is judged by its
 * line, so `threshold` belongs to its question; a rate is not.
 */
export async function fetchAlertLevel(
  { projectId, topicId, kind, measure, threshold },
  signal,
) {
  const response = await axios.get(apiPath("/tracer/topics/alerts/level/"), {
    params: {
      project_id: projectId,
      topic_id: topicId,
      kind,
      measure,
      ...(threshold ? { threshold } : {}),
    },
    signal,
  });
  return result(response);
}

export function useAlertLevel(asked, { enabled = true } = {}) {
  return useQuery({
    queryKey: [
      ...topicsKeys.alerts(asked.projectId, asked.topicId),
      "level",
      asked.kind,
      asked.measure,
      asked.threshold ?? null,
    ],
    queryFn: ({ signal }) => fetchAlertLevel(asked, signal),
    enabled,
    staleTime: 60_000,
    // A new line keeps the last answer until its own is there.
    placeholderData: keepPreviousData,
    retry: 1,
    meta: { errorHandled: true },
  });
}

/**
 * E40 / E41 as one mutation: `mutateAsync({alertId, body})` patches with an
 * id and creates without one. Every Topics read of the project refreshes.
 */
export function useSaveTopicAlert() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (variables) => {
      const { alertId, body } = saveCall(variables);
      return alertId ? updateTopicAlert(alertId, body) : createTopicAlert(body);
    },
    onSuccess: (data, variables) =>
      refreshAlerts(queryClient, projectOf(variables)),
    meta: { errorHandled: true },
  });
}

/** E42: `mutateAsync(alertId)` or `mutateAsync({alertId, project_id})`. */
export function useDeleteTopicAlert() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (variables) => deleteTopicAlert(deleteId(variables)),
    onSuccess: (data, variables) =>
      refreshAlerts(queryClient, projectOf(variables)),
    meta: { errorHandled: true },
  });
}
