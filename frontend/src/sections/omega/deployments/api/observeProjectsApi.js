import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";

export const DEPLOYMENT_OBSERVE_PROJECTS_KEY = [
  "omega-deployments",
  "observe-projects",
];

function normalizeProject(raw) {
  if (!raw || typeof raw !== "object") return null;
  const id = String(raw.id ?? raw.project_id ?? "").trim();
  const name = String(raw.name ?? "").trim();
  if (!id || !name) return null;
  return {
    id,
    name,
    projectType: raw.project_type || "observe",
    description: raw.description || "",
  };
}

export async function fetchObserveProjects({ signal } = {}) {
  const url =
    endpoints?.project?.projectObserveList || "/tracer/project/list_projects/";
  const response = await axios.get(url, {
    signal,
    params: {
      project_type: "observe",
      page_number: 0,
      page_size: 100,
    },
  });
  const result = response?.data?.result || response?.data || {};
  const list =
    (Array.isArray(result.projects) && result.projects) ||
    (Array.isArray(result.table) && result.table) ||
    (Array.isArray(result.results) && result.results) ||
    (Array.isArray(result) && result) ||
    [];
  const seen = new Set();
  const normalized = [];
  for (const item of list) {
    const project = normalizeProject(item);
    if (!project || seen.has(project.id)) continue;
    seen.add(project.id);
    normalized.push(project);
  }
  return normalized;
}

export async function createObserveProject({
  name,
  projectType = "observe",
  description = "",
}) {
  const url = endpoints?.project?.projectExperimentList || "/tracer/project/";
  const trimmedName = String(name || "").trim();
  if (!trimmedName) {
    throw new Error("Project name is required.");
  }
  const response = await axios.post(url, {
    name: trimmedName,
    project_type: projectType || "observe",
    ...(description.trim() ? { description: description.trim() } : {}),
  });
  const created = normalizeProject(
    response?.data?.result || response?.data?.project || response?.data,
  );
  if (!created) {
    throw new Error("Observe project creation returned an empty response.");
  }
  return created;
}

export function useObserveProjects({ enabled = true } = {}) {
  return useQuery({
    queryKey: DEPLOYMENT_OBSERVE_PROJECTS_KEY,
    queryFn: ({ signal }) => fetchObserveProjects({ signal }),
    enabled,
    staleTime: 30_000,
    retry: false,
  });
}

export function useCreateObserveProject() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createObserveProject,
    onSuccess: async (created) => {
      queryClient.setQueryData(DEPLOYMENT_OBSERVE_PROJECTS_KEY, (prev) => {
        const list = Array.isArray(prev) ? prev : [];
        if (list.some((p) => p.id === created.id)) return list;
        return [created, ...list];
      });
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: DEPLOYMENT_OBSERVE_PROJECTS_KEY,
        }),
        queryClient.invalidateQueries({ queryKey: ["observe-projects"] }),
        queryClient.invalidateQueries({ queryKey: ["observe-project-list"] }),
        queryClient.invalidateQueries({ queryKey: ["projects"] }),
        queryClient.invalidateQueries({ queryKey: ["tracer-projects"] }),
      ]);
    },
  });
}
