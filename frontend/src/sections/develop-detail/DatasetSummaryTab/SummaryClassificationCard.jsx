import React, { useMemo } from "react";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import PropTypes from "prop-types";
import { useDatasetRuns } from "src/api/develop/runs";
import ClassificationCard from "src/sections/common/DerivedMetrics/ClassificationCard";

/**
 * The Summary's precision/recall/F1 card: the dataset's runs scored against
 * its classification setup. The card renders nothing without a setup, without
 * a scored run or where the classification route is not offered.
 */
export default function SummaryClassificationCard({ datasetId }) {
  const runsQ = useDatasetRuns(datasetId, {
    include: "metrics",
    enabled: isDevelopEndpointOffered(endpoints?.develop?.datasetRuns?.list),
  });
  const runs = useMemo(
    () =>
      (runsQ.data?.results ?? [])
        // `null`: the run has no recorded plan. The classification read
        // refuses such a run, and every run asked with it.
        .filter((r) => r.comparison_group !== null)
        .map((r) => ({
          run_id: r.run_id,
          label: r.label,
        })),
    [runsQ.data],
  );
  if (!datasetId || !runs.length) return null;
  return <ClassificationCard datasetId={datasetId} runs={runs} />;
}

SummaryClassificationCard.propTypes = { datasetId: PropTypes.string };
