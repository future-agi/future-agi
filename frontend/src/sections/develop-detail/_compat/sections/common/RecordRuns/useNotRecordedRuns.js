// K-2 (RT-09): runs started with Record off, from the same R1 read as the
// quick tests link (`include=…,quick_tests`, the same key), so the footer
// shares one complete catalog read and the dock's invalidation refreshes both.
import { useQuery } from "@tanstack/react-query";
import { datasetRunsParams, fetchDatasetRuns } from "src/api/develop/runs";
import { R1_CONFIG_INCLUDE, runConfigsKey } from "src/api/develop/r2";
import { notRecordedOf } from "src/sections/common/RecordRuns/recordModel";

export default function useNotRecordedRuns(datasetId) {
  const params = datasetRunsParams({
    include: `${R1_CONFIG_INCLUDE},quick_tests`,
  });
  return useQuery({
    queryKey: runConfigsKey(datasetId, params),
    queryFn: ({ signal }) => fetchDatasetRuns(datasetId, params, signal),
    select: (res) => notRecordedOf(res.data?.result?.results),
    enabled: Boolean(datasetId),
  });
}
