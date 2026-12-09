import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { useDatasetRuns } from "src/api/develop/runs";
import ClassificationCard from "src/sections/common/DerivedMetrics/ClassificationCard";

/**
 * The Summary's precision/recall/F1 card: the dataset's runs scored against
 * its classification setup. The card renders nothing without a setup, without
 * a scored run or where the classification route is not offered.
 */
export default function SummaryClassificationCard({ datasetId }) {
  const runsQ = useDatasetRuns(datasetId, { include: "metrics" });
  const runs = useMemo(
    () =>
      (runsQ.data?.results ?? []).map((r) => ({
        run_id: r.run_id,
        label: r.label,
      })),
    [runsQ.data],
  );
  if (!datasetId || !runs.length) return null;
  return <ClassificationCard datasetId={datasetId} runs={runs} />;
}

SummaryClassificationCard.propTypes = { datasetId: PropTypes.string };
