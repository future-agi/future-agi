import { rowViewKeys } from "./row-view";

export const commentGridKey = (datasetId) => ["comment-grid", datasetId];

export async function refreshCommentGrid(queryClient, datasetId) {
  const pages = { queryKey: ["dataset-detail", datasetId] };
  // Cancel old reads before marking every cached footer view/page stale.
  await queryClient.cancelQueries(pages);
  await queryClient.invalidateQueries({ ...pages, refetchType: "none" });
  await queryClient.invalidateQueries({
    queryKey: [...rowViewKeys.all(datasetId), "row"],
  });
  // AG Grid does not observe React Query. Tell mounted datasources to reload.
  queryClient.setQueryData(commentGridKey(datasetId), (n = 0) => n + 1);
}
