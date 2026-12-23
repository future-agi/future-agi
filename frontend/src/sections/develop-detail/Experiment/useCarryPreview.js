import { useMemo } from "react";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import { useCarryOverPreview } from "src/api/develop/experiment-create";
import { carryOverPreviewBody } from "./experimentBody";
import {
  CARRY_OVER_OFFERED,
  carryMoved,
  savedVersionIdOf,
} from "./costEstimateModel";

/** The dataset version number the form runs on (the latest when none is picked). */
export const versionNumberOf = (values, versions) => {
  const latest = Math.max(0, ...(versions ?? []).map((v) => v.number));
  return (
    (versions ?? []).find((v) => v.id === values?.datasetVersionId)?.number ??
    latest
  );
};

/**
 * The server's count of rows a Start from carries over (read-only). Asks only
 * when a source ran on an older dataset version (also with the toggle off,
 * so turning it back on has its counts); the same request everywhere it is read, so the answer is shared.
 * @returns {{preview: object|null, failed: boolean}}
 */
export function useCarryPreview({
  values,
  versions,
  savedVersions,
  datasetId,
}) {
  const sf = values?.startFrom;
  const moved = carryMoved({
    source: sf,
    versionNumber: versionNumberOf(values, versions),
    versionId: savedVersionIdOf(values, savedVersions),
  });
  // Not asked while carry over is not offered: with no count, every estimate
  // prices all the rows, which is what runs.
  const on = CARRY_OVER_OFFERED && moved;
  const runsKey = JSON.stringify(values?.promptConfig ?? null);
  const evalsKey = JSON.stringify(values?.userEvalMetrics ?? null);
  const body = useMemo(
    () => (on ? carryOverPreviewBody(values, { datasetId }) : null),
    // The preview depends on the source, the version, the runs and evaluators.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      on,
      datasetId,
      sf?.experimentId,
      values?.datasetVersionId,
      runsKey,
      evalsKey,
    ],
  );
  const { preview, failed } = useCarryOverPreview(body, {
    enabled: on && isDevelopEndpointOffered(endpoints?.develop?.experiment?.carryOverPreview),
  });
  return { preview, failed };
}
