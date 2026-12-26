import { useMemo } from "react";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import { useCarryOverPreview } from "src/api/develop/experiment-create";
import { useRunExperimentStoreShallow } from "../states";
import { EXPERIMENT_STEP } from "./constants";
import { carryOverPreviewBody } from "./serverBody";
import { carryMoved, savedVersionIdOf } from "./costEstimateModel";

/** The dataset version number the form runs on (the latest when none is picked). */
export const versionNumberOf = (values, versions) => {
  const latest = Math.max(0, ...(versions ?? []).map((v) => v.number));
  return (
    (versions ?? []).find((v) => v.id === values?.datasetVersionId)?.number ??
    latest
  );
};

const NOT_COUNTED = Object.freeze({
  preview: null,
  failed: false,
  reason: null,
  pending: false,
});

/**
 * The server's count of rows a Start from carries over (creates nothing). Asked
 * on Review only, where the form is complete and Run waits for it: the server
 * counts by copying the dataset. Every reader sends the same request, so the
 * answer is shared.
 * @returns {{preview: object|null, failed: boolean, reason: string|null,
 *   pending: boolean}}  pending: asked and not answered yet
 */
export function useCarryPreview({
  values,
  versions,
  savedVersions,
  runsCurrentRows = false,
  columns,
  datasetId,
}) {
  const onReview = useRunExperimentStoreShallow(
    (state) => state.currentStep === EXPERIMENT_STEP.REVIEW,
  );
  const offered = isDevelopEndpointOffered(
    endpoints?.develop?.experiment?.carryOverPreview,
  );
  const on =
    onReview &&
    offered &&
    carryMoved({
      source: values?.startFrom,
      versionNumber: versionNumberOf(values, versions),
      versionId: savedVersionIdOf(values, savedVersions),
      currentRows: runsCurrentRows,
    });
  const body = useMemo(
    () => (on ? carryOverPreviewBody(values, { datasetId, columns }) : null),
    [on, values, datasetId, columns],
  );
  const count = useCarryOverPreview(body, { enabled: on });
  return on ? count : NOT_COUNTED;
}
