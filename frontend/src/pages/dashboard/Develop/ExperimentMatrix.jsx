import React, { useMemo } from "react";
import { Helmet } from "react-helmet-async";
import { useParams, useSearchParams } from "react-router-dom";
import { useExperimentDetail } from "src/api/develop/runs";
import MatrixView from "src/sections/experiment-detail/matrix/MatrixView";
import ExperimentRunHistory, {
  matrixHistoryRuns,
  useExperimentRunHistory,
} from "src/sections/experiment-detail/ExperimentRunHistory";

/**
 * `/dashboard/develop/experiment/:experimentId/matrix` (R2-SPEC P1): the
 * experiment's runs in the Matrix. Baseline = `?baseline=` when it is one of
 * the runs in view, else the first of them.
 * The read lines up only runs that share one dataset version, trial plan
 * and evaluators. The default skips runs without an available trial plan.
 * Run history can still be used to choose a different group.
 */
export default function ExperimentMatrix() {
  const { experimentId } = useParams();
  const [searchParams] = useSearchParams();
  const { data: experiment } = useExperimentDetail(experimentId);
  const allRuns = useMemo(() => experiment?.runs ?? [], [experiment]);
  const history = useExperimentRunHistory(allRuns, { forMatrix: true });
  const runIds = matrixHistoryRuns(history).map((r) => r.run_id);
  const missingPlan = history.runs.length > 0 && runIds.length === 0;
  const requested = searchParams.get("baseline");
  const baselineId = runIds.includes(requested) ? requested : runIds[0] ?? null;
  return (
    <>
      <Helmet>
        <title>Experiment Matrix</title>
      </Helmet>
      <ExperimentRunHistory history={history} />
      <MatrixView
        mode="experiment"
        datasetId={experiment?.dataset_id}
        experimentId={experimentId}
        runIds={runIds}
        baselineId={baselineId}
        missingPlan={missingPlan}
      />
    </>
  );
}
