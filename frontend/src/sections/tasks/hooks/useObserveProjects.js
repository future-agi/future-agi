import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

// The Observe projects a task can target. One query key, so the Project field
// and the preview pane read the same cached answer.
export function useObserveProjects({ enabled = true } = {}) {
  const { data: projectsList, isSuccess: projectsListLoaded } = useQuery({
    queryKey: ["project-list"],
    queryFn: () =>
      axios.get(endpoints.project.listProjects(), {
        params: { project_type: "observe" },
      }),
    select: (data) => data.data?.result?.projects,
    enabled,
  });
  // Only a list that loaded and came back empty means there is nothing to
  // pick; while loading or after an error the picker keeps its plain text.
  const noObserveProjects =
    projectsListLoaded &&
    Array.isArray(projectsList) &&
    projectsList.length === 0;
  return { projectsList, projectsListLoaded, noObserveProjects };
}
