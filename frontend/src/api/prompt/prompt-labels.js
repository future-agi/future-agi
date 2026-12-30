import { useInfiniteQuery } from "@tanstack/react-query";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import axios, { endpoints } from "src/utils/axios";

// Custom labels belong to one workspace, so the key names it. Mutations
// invalidate the ["prompt-labels"] prefix.
export const useGetPromptLabels = () => {
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  return useInfiniteQuery({
    queryKey: ["prompt-labels", currentOrganizationId, currentWorkspaceId],
    queryFn: ({ pageParam }) =>
      axios.get(endpoints.develop.runPrompt.promptLabels, {
        params: {
          page: pageParam,
          limit: 10,
        },
      }),
    getNextPageParam: ({ data }) =>
      data?.next ? data?.current_page + 1 : null,
    initialPageParam: 1,
    staleTime: Infinity,
    select: (data) => data.pages.flatMap((page) => page.data.results),
  });
};
