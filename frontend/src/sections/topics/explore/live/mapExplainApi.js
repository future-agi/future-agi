import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { topicsKeys } from "../api/topicsKeys";
import { errorStatus } from "../api/configApi";

// What one group, failing part or selection on the map means (E34, POST
// /tracer/topics/map/explain/): the words that set it apart, what stands
// out, typical members and edge cases, the nearest groups, the paired
// grouping and the actions its panel offers. The server keeps each answer
// for 10 minutes and allows 120 fresh look-ups an hour, so the panel keeps
// an answer as long: opening a group again, or stepping back to it with
// Tab, reads nothing.

// The server's own selection limit.
export const MAX_EXPLAIN_IDS = 5000;
const KEEP_MS = 10 * 60_000;
// A refused look-up (gone, not ready, too many) is not tried again.
const REFUSED = new Set([400, 403, 404, 409, 429]);

/** The look-up's target: one group, one failing part or some dots. */
export function explainTarget({ clusterId, lobeId, ids }) {
  if (lobeId) return { lobe_id: lobeId };
  if (clusterId) return { cluster_id: clusterId };
  if (ids?.length) return { unit_ids: [...ids].slice(0, MAX_EXPLAIN_IDS) };
  return null;
}

export async function readMapExplain(body, signal) {
  const response = await axios.post(
    apiPath("/tracer/topics/map/explain/"),
    body,
    { signal },
  );
  const result = response?.data?.result;
  if (!result || typeof result !== "object")
    throw new Error("The map returned no explanation.");
  return result;
}

/**
 * One target explained for a week (`week` "this", the map's default, or
 * "last"). `target` is explainTarget's shape; null reads nothing.
 */
export function useMapExplain({
  projectId,
  lens,
  layoutVersion,
  target,
  week = "this",
}) {
  const body = target
    ? {
        project_id: projectId,
        lens,
        ...(layoutVersion ? { layout_version: layoutVersion } : {}),
        target,
        window: week,
      }
    : null;
  return useQuery({
    queryKey: topicsKeys.mapExplain(
      projectId,
      lens,
      layoutVersion ?? "",
      week,
      body ? JSON.stringify(target) : "",
    ),
    queryFn: ({ signal }) => readMapExplain(body, signal),
    enabled: Boolean(projectId && body),
    staleTime: KEEP_MS,
    gcTime: KEEP_MS,
    retry: (n, error) => n < 1 && !REFUSED.has(errorStatus(error)),
    meta: { errorHandled: true },
  });
}
