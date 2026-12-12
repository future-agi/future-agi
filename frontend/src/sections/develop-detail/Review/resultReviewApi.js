import { useQuery } from "@tanstack/react-query";
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

const reviewEndpoint = (datasetId) =>
  uncontractedApiPath("/model-hub/datasets/{dataset_id}/result-reviews/", {
    dataset_id: datasetId,
  });

export function useResultReviewCapabilities(datasetId, enabled) {
  return useQuery({
    queryKey: ["result-review-capabilities", datasetId],
    queryFn: async () =>
      (await axios.get(reviewEndpoint(datasetId))).data.result,
    enabled: Boolean(datasetId && enabled),
    retry: false,
    staleTime: 60_000,
    meta: { errorHandled: true },
  });
}

/** One atomic server write, preserving immutable run/example provenance. */
export async function sendResultsToReview(datasetId, payload) {
  return (await axios.post(reviewEndpoint(datasetId), payload)).data.result;
}
