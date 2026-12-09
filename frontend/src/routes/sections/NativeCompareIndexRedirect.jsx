import { Navigate, useLocation, useParams } from "react-router-dom";
import { useDatasetRuns } from "src/api/develop/runs";
import { compareOpeningTab } from "src/sections/develop-detail/ExperimentTab/leaderboardModel";
import { parseRunsParam } from "src/sections/experiment-detail/results/useResultsUrlState";

// `/compare` for native runs -> the tab Compare links open (compareOpeningTab),
// keeping ?runs=&baseline=; filters or review links open `data`. Nothing
// renders until the dataset's runs resolve. Loaded lazily from the dashboard
// routes so its models stay out of the entry chunk.
export default function NativeCompareIndexRedirect() {
  const { search } = useLocation();
  const { dataset } = useParams();
  const params = new URLSearchParams(search);
  const runIds = parseRunsParam(params.get("runs"));
  const { data, isError } = useDatasetRuns(dataset, {
    enabled: runIds.length > 0,
  });
  if (runIds.length && !data && !isError) return null;
  const runs = (data?.results ?? []).filter((r) => runIds.includes(r.run_id));
  const tab =
    params.get("filters") || params.get("review")
      ? "data"
      : compareOpeningTab(runIds, params.get("baseline")?.trim() || null, runs);
  return <Navigate to={{ pathname: tab, search }} replace />;
}
