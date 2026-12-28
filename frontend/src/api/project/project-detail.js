import { useQuery, keepPreviousData } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// One cache entry per project for GET /tracer/project/{id}/. Every reader of
// that response (the project pages and the header tag editor) uses this key
// and fetcher, so a page load sends one request instead of one per reader.
export const projectDetailQueryKey = (projectId) => [
  "project-detail",
  projectId,
];

export const projectDetailWithTracesQueryKey = (projectId) => [
  ...projectDetailQueryKey(projectId),
  "voice",
];

export const fetchProjectDetail = (projectId, config) =>
  config !== undefined
    ? axios.get(endpoints.project.projectExperimentDetail(projectId), config)
    : axios.get(endpoints.project.projectExperimentDetail(projectId));

export const fetchProjectDetailWithTraces = (projectId, config = {}) =>
  fetchProjectDetail(projectId, {
    ...config,
    params: { ...config.params, include_has_traces: true },
  });

export const useGetProjectDetails = (
  projectId,
  enabled = true,
  keepPrevious = false,
  // `errorHandled`: the caller shows its own page for a failed read (the
  // Insights hub's "unavailable" page), so no app-wide toast repeats it.
  { errorHandled = false, includeHasVoiceCalls = false } = {},
) => {
  return useQuery({
    queryKey: includeHasVoiceCalls
      ? projectDetailWithTracesQueryKey(projectId)
      : projectDetailQueryKey(projectId),
    queryFn: () =>
      includeHasVoiceCalls
        ? fetchProjectDetailWithTraces(projectId)
        : fetchProjectDetail(projectId),
    select: (d) => d?.data?.result,
    enabled: enabled,
    staleTime: 1 * 60 * 1000, // 1 min stale time
    // Opt-in: hold last value across refetch so `source` never flickers
    // undefined. Off by default — callers whose projectId is user-switchable
    // rely on undefined-while-fetching to gate project-kind resolution.
    ...(keepPrevious ? { placeholderData: keepPreviousData } : {}),
    ...(errorHandled ? { meta: { errorHandled: true } } : {}),
  });
};

export const useGetProjectVersionDetail = (runId) => {
  return useQuery({
    queryKey: ["project-detail", "projectVersion", runId],
    queryFn: () => axios.get(endpoints.project.getProjectVersion(runId)),
    select: (d) => d.data,
    staleTime: 1 * 60 * 1000, // 1 min stale time
  });
};

export const useGetProjectEvalConfigs = (projectId, options = {}) => {
  return useQuery({
    queryKey: ["project-detail", "eval-configs", projectId],
    queryFn: () =>
      axios.get(endpoints.project.getEvalConfigs, {
        params: { project_id: projectId },
      }),
    select: (d) => d.data?.result,
    enabled: Boolean(projectId),
    ...options,
  });
};
