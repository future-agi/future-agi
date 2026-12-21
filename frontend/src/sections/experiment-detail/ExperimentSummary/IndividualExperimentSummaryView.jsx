import { Alert, Box, Button } from "@mui/material";
import React, { useMemo } from "react";
import ExperimentSummaryTable from "./ExperimentSummaryTable";
import ExperimentEvaluationChart from "./ExperimentEvaluationChart";
import { useQuery } from "@tanstack/react-query";
import { useParams } from "react-router";
import axios, { endpoints } from "src/utils/axios";
import { useGetExperimentDetails } from "src/hooks/useGetExperimentDetails";
import { CLASSIC_EXPERIMENT_COPY } from "src/launch/classicExperimentCopy";
import { OTHER_EXPERIMENTS_COPY } from "src/sections/develop-detail/ExperimentTabClassic/otherExperimentsCopy";
import { ExperimentSummaryStaticColumnDefs } from "./tableConfig";
import ExperimentEvalCellRenderer from "./CustomRenderers/ExperimentEvalCellRenderer";
import RankWithIndexRenderer from "./CustomRenderers/RankWithIndexRenderer";
import { LoadingScreen } from "src/components/loading-screen";

const IndividualExperimentSummaryView = () => {
  const { individualExperimentId } = useParams();

  const {
    data: experimentDatasetMetadata,
    isLoading: isMetadataLoading,
    isError: isMetadataError,
  } = useQuery({
    queryKey: [
      "individual-experiment-dataset-metadata",
      individualExperimentId,
    ],
    queryFn: () =>
      axios.get(
        endpoints.develop.individualExperimentDataset(individualExperimentId),
        { params: { page_size: 1, current_page_index: 0 } },
      ),
    select: (e) => e?.data?.result?.metadata,
  });

  const isMetadataSettled = !isMetadataLoading || isMetadataError;
  const summaryExperimentId =
    experimentDatasetMetadata?.experiment_id ||
    experimentDatasetMetadata?.experimentId ||
    individualExperimentId;

  const {
    data: experimentDetail,
    isLoading: isDetailLoading,
    isPending: isDetailPending,
    isSuccess: isDetailSuccess,
    isError: isDetailError,
    refetch: refetchDetail,
  } = useGetExperimentDetails(isMetadataSettled ? summaryExperimentId : null);

  const hasSnapshot = Boolean(experimentDetail?.snapshot_dataset_id);
  const noSummary = (isDetailSuccess || Boolean(experimentDetail)) && !hasSnapshot;

  const {
    data,
    isLoading: isSummaryLoading,
    isPending: isSummaryPending,
  } = useQuery({
    queryKey: ["experiment-summary", summaryExperimentId],
    enabled: Boolean(summaryExperimentId) && isMetadataSettled && hasSnapshot,
    queryFn: () =>
      axios.get(endpoints.develop.experiment.getSummary(summaryExperimentId)),
    select: (e) => e?.data?.result,
  });

  const columns = useMemo(() => {
    let colData = [];
    if (data?.metadata?.is_winner_chosen || data?.metadata?.isWinnerChosen) {
      colData.push({
        field: "rank",
        headerCellRenderer: null,
        headerName: "Ranking",
        width: 100,
        cellRenderer: RankWithIndexRenderer,
      });
    }

    colData = [...colData, ...ExperimentSummaryStaticColumnDefs];

    for (const eachCol of data?.column_config || data?.columnConfig || []) {
      colData.push({
        field: eachCol?.name,
        headerName: eachCol?.name,
        cellRenderer: ExperimentEvalCellRenderer,
        cellStyle: {
          padding: 0,
        },
        flex: 1,
        minWidth: 150,
      });
    }

    return colData;
  }, [data]);

  if (noSummary) {
    return (
      <Box sx={{ p: 1.5 }}>
        <Alert
          severity="info"
          role="status"
          data-testid="summary-not-available"
        >
          {OTHER_EXPERIMENTS_COPY.summaryNotAvailable}
        </Alert>
      </Box>
    );
  }

  if (isDetailError && !experimentDetail) {
    return (
      <Box sx={{ p: 1.5 }}>
        <Alert
          severity="error"
          action={
            <Button onClick={() => refetchDetail()}>
              {CLASSIC_EXPERIMENT_COPY.retry}
            </Button>
          }
        >
          {CLASSIC_EXPERIMENT_COPY.summaryReadFailed}
        </Alert>
      </Box>
    );
  }

  if (
    isMetadataLoading ||
    isDetailLoading ||
    (isMetadataSettled && Boolean(summaryExperimentId) && isDetailPending) ||
    isSummaryLoading ||
    (hasSnapshot && isSummaryPending)
  ) {
    return <LoadingScreen />;
  }

  return (
    <Box
      sx={{
        padding: "12px",
        flex: 1,
        overflowY: "auto",
        display: "flex",
        gap: 2,
        flexDirection: "column",
      }}
    >
      <ExperimentSummaryTable
        columns={columns}
        rows={data?.table_data || data?.tableData}
        evalsList={data?.column_config || data?.columnConfig}
        legacyExperimentId={summaryExperimentId}
      />
      <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
        {(data?.column_config || data?.columnConfig)?.map((col) => (
          <ExperimentEvaluationChart
            key={col.id ?? col.name}
            col={col}
            rows={data?.table_data || data?.tableData}
          />
        ))}
      </Box>
    </Box>
  );
};

export default IndividualExperimentSummaryView;
