import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button } from "@mui/material";
import { useParams, useSearchParams } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import {
  shouldUseClassicSummaryFallback,
  useExperimentDetail,
} from "src/api/develop/runs";
import ClassicExperimentSummary from "src/sections/experiment-detail-classic/ClassicExperimentSummary";
import useDatasetColumnsLite from "src/sections/develop/useDatasetColumnsLite";
import ExperimentAnalysisView from "./Analysis/ExperimentAnalysisView";
import SummaryEvaluators from "./SummaryEvaluators";
import ExperimentRunHistory, {
  useExperimentComparison,
} from "../ExperimentRunHistory";

function ExpectedColumnPicker({ datasetId, value, onChange }) {
  const query = useDatasetColumnsLite(datasetId, {
    meta: { errorHandled: true },
  });
  return (
    <>
      <Box component="label">
        Expected column{" "}
        <select
          aria-label="Expected column"
          value={value}
          onChange={(event) => onChange(event.target.value)}
          disabled={query.isLoading}
        >
          <option value="">None</option>
          {(query.data ?? []).map((column) => (
            <option key={column.id} value={column.id}>
              {column.name}
            </option>
          ))}
        </select>
      </Box>
      {query.isError && (
        <Alert
          severity="error"
          action={
            <Button color="inherit" onClick={() => query.refetch()}>
              Retry
            </Button>
          }
        >
          Columns could not be loaded.
        </Alert>
      )}
    </>
  );
}
ExpectedColumnPicker.propTypes = {
  datasetId: PropTypes.string,
  value: PropTypes.string,
  onChange: PropTypes.func,
};

/**
 * `/dashboard/develop/experiment/:id/summary`: the analysis of the
 * experiment's runs (PRODUCT-SPEC §3.13). Baseline = `baseline=` when it is
 * one of the experiment's runs (or `none`), else the pinned dataset
 * baseline when it is in the experiment, else run A; a one-run
 * experiment shows absolute values.
 */
const ExperimentSummaryView = () => {
  const { experimentId } = useParams();
  const [searchParams] = useSearchParams();
  const [expected, setExpected] = useState({});
  const {
    data: experiment,
    isLoading,
    isError,
    isFetching,
    refetch,
  } = useExperimentDetail(experimentId);
  const {
    history,
    runs: comparedRuns,
    linked,
    apart,
  } = useExperimentComparison(experiment?.runs);
  const expectedColumnId =
    expected.datasetId === experiment?.dataset_id
      ? expected.columnId || ""
      : "";

  if (isLoading) return <LoadingScreen />;
  if (isError || !experiment) {
    return (
      <Alert
        severity="error"
        action={
          <Button
            color="inherit"
            disabled={isFetching}
            onClick={() => refetch()}
          >
            Retry
          </Button>
        }
      >
        Experiment details could not be loaded. Retry to load the Summary.
      </Alert>
    );
  }

  // Wizard-created and pre-V2 snapshot-backed experiments write no canonical
  // ExperimentRun rows; route their Summary to the classic V2 stats view so
  // real variant and evaluation results render instead of an empty 0-run state.
  if (shouldUseClassicSummaryFallback(experiment)) {
    return <ClassicExperimentSummary />;
  }

  // The detail hook rejects unavailable or incomplete canonical run catalogs.
  const runIds = comparedRuns.map((r) => r.run_id);
  const requested = searchParams.get("baseline");
  const focusedRun = searchParams.get("run");
  // No `baseline=`: prefer a focused `run=` when present, else the analysis
  // picks the dataset's pinned baseline when it is one of these runs, else
  // run A (R3 P5 MUST 3).
  const baselineId =
    runIds.length < 2
      ? "none"
      : requested === "none" || runIds.includes(requested)
        ? requested
        : runIds.includes(focusedRun)
          ? focusedRun
          : undefined;

  return (
    <>
      <ExperimentRunHistory
        history={history}
        selectedRuns={linked ?? undefined}
        apartRuns={apart ?? undefined}
      />
      <SummaryEvaluators experimentId={experimentId} runIds={runIds} />
      <ExperimentAnalysisView
        datasetId={experiment.dataset_id}
        runIds={runIds}
        runs={comparedRuns}
        baselineId={baselineId}
        mode="experiment"
        expectedColumnId={expectedColumnId}
        // Every run of the experiment, as the header counts them (the
        // detail read refuses an incomplete catalog).
        experimentRunCount={experiment.runs?.length ?? runIds.length}
      >
        <ExpectedColumnPicker
          datasetId={experiment.dataset_id}
          value={expectedColumnId}
          onChange={(columnId) =>
            setExpected({ datasetId: experiment.dataset_id, columnId })
          }
        />
      </ExperimentAnalysisView>
    </>
  );
};

export default ExperimentSummaryView;
