import React, { useMemo } from "react";
import { Helmet } from "react-helmet-async";
import { useParams, useSearchParams } from "react-router-dom";
import { useDatasetRuns, useExperimentDetail } from "src/api/develop/runs";
import ErrorState from "src/sections/common/ux/ErrorState";
import PathsView from "src/sections/experiment-detail/paths/PathsView";
import { claimedResultSurfaceShown } from "src/sections/experiment-detail/resultSurfaceGate";
import { experimentDefaultBaseline } from "src/sections/experiment-detail/results/useResultsUrlState";

export default function ExperimentPaths() {
  return claimedResultSurfaceShown("exp.results.paths") ? (
    <ExperimentPathsContent />
  ) : null;
}

function ExperimentPathsContent() {
  const { experimentId } = useParams();
  const [searchParams] = useSearchParams();
  const {
    data: experiment,
    isLoading,
    error,
    refetch,
  } = useExperimentDetail(experimentId);
  const runs = useMemo(() => experiment?.runs ?? [], [experiment]);
  const runIds = useMemo(() => runs.map((r) => r.run_id), [runs]);
  const datasetId = experiment?.dataset_id;
  const { data: datasetRuns } = useDatasetRuns(datasetId);
  const baselineId = experimentDefaultBaseline(
    runIds,
    searchParams.get("baseline"),
    datasetRuns?.pinned_run_id,
  );

  return (
    <>
      <Helmet>
        <title>Experiment Paths</title>
      </Helmet>
      {error && !experiment ? (
        <ErrorState thing="this experiment" error={error} onRetry={refetch} />
      ) : (
        <PathsView
          datasetId={datasetId}
          experimentId={experimentId}
          runIds={runIds}
          runsLoading={isLoading}
          baselineId={baselineId}
        />
      )}
    </>
  );
}
