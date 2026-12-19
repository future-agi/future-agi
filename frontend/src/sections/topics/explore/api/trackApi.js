import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";

// Track as a topic: an Insights category or an Ask answer becomes a topic,
// and a report reads which of its categories Topics already counts. Every
// apiPath call sits inside a function, as the generated surface lists the
// Topics paths only after wiring. Errors are the axios customError
// ({statusCode, code, message}); every query handles its own.

export const TRACK_PATH = "/tracer/topics/track/";
const TRACKED_STALE_MS = 30_000;

export const trackKeys = {
  tracked: (projectId, configId) => [
    "topics",
    "track",
    "tracked",
    projectId,
    configId,
  ],
  // The report's categories the server said Topics already counts as
  // another topic (`{category id: existing}`), kept for the session: the
  // server says so only when asked to add one.
  matched: (projectId, configId) => [
    "topics",
    "track",
    "matched",
    projectId,
    configId,
  ],
};

const resultOf = (response) => response?.data?.result;

/**
 * Adds a topic: `{project_id, lens, name, description, force, from}` →
 * `{topic_id, status, already_exists, existing?, near_duplicate?}`.
 */
export function useTrackTopic() {
  return useMutation({
    mutationFn: async (body) =>
      resultOf(await axios.post(apiPath("/tracer/topics/track/"), body)),
    meta: { errorHandled: true },
  });
}

/**
 * The categories of one report already tracked as topics,
 * `[{category_id, topic_id, lens, name, status, sorting}]`. With `lens`
 * (the Topics lens the report's categories go to), the categories an active
 * topic of that lens already counts by name come back too, and are kept as
 * the report's matches (`trackKeys.matched`), so their rows say so before
 * they are clicked.
 */
export function useTrackedCategories(
  projectId,
  configId,
  { enabled = true, lens = null } = {},
) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: trackKeys.tracked(projectId, configId),
    queryFn: async ({ signal }) => {
      const result = resultOf(
        await axios.get(apiPath("/tracer/topics/track/"), {
          params: {
            project_id: projectId,
            config_id: configId,
            ...(lens ? { lens } : {}),
          },
          signal,
        }),
      );
      const found = {};
      const matches = Array.isArray(result?.matches) ? result.matches : [];
      matches.forEach((match) => {
        if (match?.category_id && match?.topic_id)
          found[String(match.category_id)] = match;
      });
      // One the server answered when it was asked to add stands.
      const keep = (prev) => ({ ...found, ...(prev || {}) });
      const key = trackKeys.matched(projectId, configId);
      if (Object.keys(found).length) queryClient.setQueryData(key, keep);
      return Array.isArray(result?.tracked) ? result.tracked : [];
    },
    enabled: Boolean(projectId && configId) && enabled,
    staleTime: TRACKED_STALE_MS,
    meta: { errorHandled: true },
  });
}
