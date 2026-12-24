import { useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { readNewer, refreshPoll } from "../../api/refreshing";
import { topicsKeys } from "../../api/topicsKeys";
import { errorStatus } from "../../api/configApi";

// The reads behind Edit topics, a new grouping and the settings drawer: a
// lens's change history (E26 GET), a suggested split of one topic (E27), the
// live preview of a topic of your own (E28) and the All projects read (E21).
// Every apiPath call sits inside a function, as the other Topics clients do.

const result = (response) => response?.data?.result ?? null;
const NOT_RETRIED = new Set([400, 402, 403, 404, 409, 429]);
const retry = (failures, error) =>
  !NOT_RETRIED.has(errorStatus(error)) && failures < 1;

/** GET /tracer/topics/edits/: `{version, edits}`, newest first. */
export async function fetchEditHistory(projectId, lens, signal) {
  return result(
    await axios.get(apiPath("/tracer/topics/edits/"), {
      params: { project_id: projectId, lens },
      signal,
    }),
  );
}

/** A lens's newest taxonomy version and its last 100 changes. */
export function useEditHistory(projectId, lens, enabled = true) {
  return useQuery({
    queryKey: topicsKeys.edits(projectId, lens),
    queryFn: ({ signal }) => fetchEditHistory(projectId, lens, signal),
    enabled: Boolean(enabled && projectId && lens),
    retry,
    meta: { errorHandled: true },
  });
}

/** POST /tracer/topics/split-suggest/: `{suggestions}` for one topic. */
export async function suggestSplit({ projectId, topicId }) {
  return result(
    await axios.post(apiPath("/tracer/topics/split-suggest/"), {
      project_id: projectId,
      topic_id: topicId,
    }),
  );
}

/**
 * POST /tracer/topics/add-preview/: how many units a week a topic of your
 * own would hold, by day, where they sit today, and 5 examples.
 */
export async function previewOwnTopic(body, signal) {
  return result(
    await axios.post(apiPath("/tracer/topics/add-preview/"), body, { signal }),
  );
}

/**
 * GET /tracer/topics/org-overview/: every project with what Topics found in
 * it over the window, the topics several share and the biggest movers.
 */
// One read answers both the All projects overview and the pick cards'
// headlines (``select``): the same key, so they share a single request.
// `filters` (API filters of System fields) narrow every project; a filtered
// read keeps the page it replaces on screen until it lands. `part` "counts"
// asks for the page's first answer under a filter: each project's numbers
// without its topics, the shared topics or the movers, sent beside the full
// read so the numbers paint first (the server reads the filter once for
// both). It keeps nothing on screen in its place.
export function useOrgOverview(
  range,
  enabled = true,
  select = undefined,
  filters = undefined,
  part = "all",
) {
  const narrowed = filters?.length ? JSON.stringify(filters) : undefined;
  const counts = part === "counts";
  const client = useQueryClient();
  const queryKey = topicsKeys.org({
    view: counts ? "counts" : "overview",
    ...range,
    ...(narrowed && { filters: narrowed }),
  });
  const read = async (signal) =>
    result(
      await axios.get(apiPath("/tracer/topics/org-overview/"), {
        params: {
          ...range,
          filters: narrowed,
          ...(counts && { part: "counts" }),
        },
        signal,
      }),
    );
  return useQuery({
    queryKey,
    select,
    queryFn: ({ signal }) =>
      readNewer(() => read(signal), client, queryKey, signal),
    enabled: Boolean(enabled),
    staleTime: 60_000,
    // Asked again while the server builds a newer page than its answer.
    refetchInterval: (query) => refreshPoll(query.state),
    placeholderData: narrowed && !counts ? (previous) => previous : undefined,
    retry,
    meta: { errorHandled: true },
  });
}
