import { uncontractedApiPath } from "src/api/contracts/api-surface";
import axios from "src/utils/axios";

// POST /model-hub/datasets/{dataset_id}/trace-runs/: score traces already
// sent to an Observe project as an external run. `preview: true` reads and
// matches only; nothing is created. The envelope's `result` is returned.
// The route is not in the generated Swagger surface yet, so the path is
// built here through uncontractedApiPath().
export const traceRunsUrl = (datasetId) =>
  uncontractedApiPath("/model-hub/datasets/{dataset_id}/trace-runs/", {
    dataset_id: datasetId,
  });

export async function postTraceRun(datasetId, body, options = {}) {
  const res = await axios.post(traceRunsUrl(datasetId), body, options);
  return res?.data?.result ?? null;
}
