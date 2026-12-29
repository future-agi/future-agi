import React, { useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import {
  scoreErrorOf,
  useCustomPrices,
} from "src/sections/evals/alignment/alignmentApi";
import {
  costClause,
  judgeCallsCost,
} from "src/sections/evals/alignment/judgeCost";
import { paths } from "src/routes/paths";
import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";

function normalizeId(val) {
  if (val === undefined || val === null) return null;
  const trimmed = String(val).trim();
  return trimmed || null;
}

function resolveColumnNameMapping(mapping, columns) {
  if (!mapping || typeof mapping !== "object") return {};
  const idToName = {};
  if (Array.isArray(columns)) {
    columns.forEach((col) => {
      const id = normalizeId(col?.id);
      const name = normalizeId(col?.name);
      if (id && name) {
        idToName[id] = name;
      }
    });
  }
  const resolved = {};
  Object.entries(mapping).forEach(([rawKey, rawVal]) => {
    const key = normalizeId(rawKey);
    const val = normalizeId(rawVal);
    if (!key || !val) return;
    if (idToName[val]) {
      resolved[key] = idToName[val];
      return;
    }
    const dot = val.indexOf(".");
    const bracket = val.indexOf("[");
    const split =
      dot > 0 && (bracket < 0 || dot < bracket)
        ? dot
        : bracket > 0
          ? bracket
          : -1;
    if (split > 0) {
      const base = val.substring(0, split);
      if (idToName[base]) {
        resolved[key] = `${idToName[base]}${val.substring(split)}`;
        return;
      }
    }
    resolved[key] = val;
  });
  return resolved;
}

function createSafePromotionError(message) {
  const err = new Error(message);
  err.isSafeUserMessage = true;
  return err;
}

function formatScoreValue(val) {
  if (val === undefined || val === null || val === "") return null;
  return typeof val === "object" ? JSON.stringify(val) : String(val);
}

function formatPreviewScore(result) {
  if (!result || typeof result !== "object") return null;
  return formatScoreValue(result.output ?? result.score ?? result.value);
}

function extractPersistedScore(resultData) {
  if (!resultData || typeof resultData !== "object") return null;
  const candidate =
    resultData.persisted_score ??
    resultData.score ??
    resultData.progress?.score ??
    null;
  return formatScoreValue(candidate);
}

function normalizeRunProgress(progress) {
  if (!progress || typeof progress !== "object") return null;
  const totalRows = Number(progress.total_rows ?? progress.totalRows ?? 0) || 0;
  const scoredRows =
    Number(progress.scored_rows ?? progress.scoredRows ?? 0) || 0;
  const failedRows =
    Number(progress.failed_rows ?? progress.failedRows ?? 0) || 0;
  const pendingRows =
    Number(
      progress.pending_rows ??
        progress.pendingRows ??
        Math.max(0, totalRows - scoredRows - failedRows),
    ) || 0;
  return {
    status: String(progress.status || "completed"),
    totalRows,
    scoredRows,
    failedRows,
    pendingRows,
    stalled: Boolean(progress.stalled),
  };
}

const POLL_MS = 3000;
const ENDED = new Set(["completed", "partial", "failed", "cancelled"]);
const SEVERITY = { completed: "success", partial: "warning", failed: "error" };

/** What the ranked run is doing now, from the rows the server has stored. */
function runStateText({ status, totalRows, scoredRows, failedRows, stalled }) {
  const rows = `${scoredRows}/${totalRows} rows scored${
    failedRows ? `, ${failedRows} failed` : ""
  }`;
  if (status === "cancelled") return `Stopped (${rows})`;
  if (status === "failed") return `No row could be scored (${rows})`;
  if (ENDED.has(status)) return `Finished (${rows})`;
  if (stalled) return `Scoring has stopped before the last row (${rows})`;
  return `Scoring in the background (${rows})`;
}

/** The confirm before every row is scored: how many calls, and their price. */
function promoteConfirmText({ rowCount, model, datasetName, customPrices }) {
  const rows =
    rowCount > 1
      ? `all ${rowCount.toLocaleString("en-US")} rows`
      : rowCount
        ? "the 1 row"
        : "all rows";
  const cost =
    model && rowCount
      ? ` · ${costClause(judgeCallsCost(rowCount, [model], customPrices))}`
      : "";
  return `Score ${rows} of ${datasetName || "this dataset"}${cost}. Each row is charged like any evaluation run.`;
}

function buildRunHref(datasetId, runId, appUrl) {
  if (typeof appUrl === "string" && appUrl.startsWith("/dashboard/")) {
    return appUrl;
  }
  if (runId) {
    return `/dashboard/develop/${encodeURIComponent(datasetId)}/compare/data?runs=${encodeURIComponent(runId)}`;
  }
  return null;
}

/**
 * Explains that DatasetTestMode preview output is local/ephemeral (not ranked
 * on leaderboards) and promotes to a real persisted ExperimentRun on the
 * dataset so GET /model-hub/leaderboards/ ranks it, reporting the real
 * persisted run score separately from the unpersisted local preview score.
 */
export default function DatasetPreviewRankNotice({
  datasetId,
  datasetName,
  templateId,
  customEvalConfigId,
  projectId,
  result,
  mapping,
  columns,
  rowCount,
  model,
  onPromoteToRankedRun,
}) {
  const [confirming, setConfirming] = useState(false);
  const normalizedTemplateId = normalizeId(templateId);
  const normalizedConfigId = normalizeId(customEvalConfigId);
  // A run belongs to one dataset and evaluator. The others stay remembered, so
  // coming back to one never offers to score its rows a second time.
  const runKey = [datasetId, normalizedTemplateId, normalizedConfigId].join();
  const [promotions, setPromotions] = useState({});
  const {
    promoting = false,
    createdRun = null,
    promoteError = null,
  } = promotions[runKey] ?? {};
  const setPromotion = (change) =>
    setPromotions((all) => ({
      ...all,
      [runKey]: { ...all[runKey], ...change },
    }));
  const { customPrices, refresh: refreshPrices } = useCustomPrices();
  const { data: live } = useQuery({
    // eslint-disable-next-line @tanstack/query/exhaustive-deps -- both ids are in the key, read with ?. while there is no run
    queryKey: ["promoted-run", createdRun?.datasetId, createdRun?.id],
    queryFn: () =>
      axios
        .get(endpoints.develop.w5.promotePreviewRun(createdRun.datasetId), {
          params: { run_id: createdRun.id },
        })
        .then((res) => res?.data?.result ?? null),
    // The answer to the request itself says whether rows are still to do.
    enabled: Boolean(
      createdRun?.id &&
        createdRun.progress &&
        !ENDED.has(createdRun.progress.status),
    ),
    refetchInterval: (query) =>
      ENDED.has(query.state.data?.progress?.status) ? false : POLL_MS,
  });

  if (!datasetId) return null;

  const promotedRun =
    createdRun && live?.run_id === createdRun.id
      ? {
          ...createdRun,
          progress: normalizeRunProgress(live.progress),
          persistedScore: extractPersistedScore(live),
        }
      : createdRun;
  const ended =
    !promotedRun?.progress || ENDED.has(promotedRun.progress.status);

  const previewScore = formatPreviewScore(result);
  const experimentsHref = `/dashboard/develop/${encodeURIComponent(datasetId)}?tab=experiments${
    normalizedTemplateId
      ? `&evalTemplateId=${encodeURIComponent(normalizedTemplateId)}`
      : ""
  }`;
  const leaderboardsHref = paths.dashboard.leaderboards;

  // With a run id the server continues that run instead of making another.
  const handlePromote = async (resumeId) => {
    setConfirming(false);
    setPromotion({
      promoting: true,
      promoteError: null,
      // A resume that fails can be tried again.
      ...(resumeId ? {} : { createdRun: null }),
    });
    const setPromotedRun = (run) => setPromotion({ createdRun: run });
    try {
      if (!normalizedTemplateId && !normalizedConfigId) {
        throw createSafePromotionError(
          "Cannot promote preview to a ranked experiment run without an evaluation template or evaluation config. Open Dataset Experiments to attach an evaluator first.",
        );
      }

      const columnNameMapping = resolveColumnNameMapping(mapping, columns);
      const payload = {
        name: datasetName
          ? `${datasetName} ranked run`
          : `Dataset ${datasetId} ranked run`,
        ...(normalizedTemplateId
          ? { eval_template_id: normalizedTemplateId }
          : {}),
        ...(normalizedConfigId
          ? { custom_eval_config_id: normalizedConfigId }
          : {}),
        ...(Object.keys(columnNameMapping).length > 0
          ? { column_mapping: columnNameMapping }
          : {}),
        ...(resumeId ? { run_id: resumeId } : {}),
      };

      if (typeof onPromoteToRankedRun === "function") {
        const created = await onPromoteToRankedRun({
          ...payload,
          dataset_id: datasetId,
          ...(normalizeId(projectId)
            ? { project: normalizeId(projectId) }
            : {}),
          templateId: normalizedTemplateId,
          customEvalConfigId: normalizedConfigId,
          previewScore,
          previewResult: result,
        });
        const createdId =
          normalizeId(created?.run_id) || normalizeId(created?.id) || null;
        setPromotedRun({
          id: createdId,
          label:
            created?.label ||
            (created?.ordinal != null ? `#${created.ordinal}` : null),
          datasetId,
          appUrl: buildRunHref(datasetId, createdId, created?.app_url),
          metricKey: created?.metric_key || null,
          progress: normalizeRunProgress(created?.progress),
          persistedScore: extractPersistedScore(created),
          previewScore,
        });
      } else {
        const resp = await axios.post(
          endpoints.develop.w5.promotePreviewRun(datasetId),
          payload,
        );
        if (resp?.data?.status === false) {
          throw new Error(
            "Could not create a persisted ranked experiment run.",
          );
        }
        const resultData = resp?.data?.result || {};
        const createdId =
          normalizeId(resultData.run_id) || normalizeId(resultData.id) || null;
        setPromotedRun({
          id: createdId,
          label:
            resultData.label ||
            (resultData.ordinal != null ? `#${resultData.ordinal}` : null),
          datasetId,
          appUrl: buildRunHref(datasetId, createdId, resultData.app_url),
          metricKey: resultData.metric_key || null,
          progress: normalizeRunProgress(resultData.progress),
          persistedScore: extractPersistedScore(resultData),
          previewScore,
        });
      }
    } catch (err) {
      setPromotion({
        // Plan, credit and queue refusals of this request are worded for users.
        promoteError:
          [402, 403, 503].includes(err?.statusCode) ||
          (err?.isSafeUserMessage && typeof err.message === "string")
            ? scoreErrorOf(err)
            : getSafeActionErrorMessage(
                err,
                "Could not promote preview to a ranked experiment run. Open Dataset Experiments to run it directly.",
              ),
      });
    } finally {
      setPromotion({ promoting: false });
    }
  };

  return (
    <Box
      data-testid="dataset-preview-rank-notice"
      sx={{
        p: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Stack spacing={1}>
        <Typography variant="caption" color="text.secondary">
          Preview output is local only and is not ranked on leaderboards.
          Promoting creates a persisted experiment run that scores every row of
          this dataset in the background, so leaderboards can rank it; local
          preview scores are not copied to leaderboards. The run uses the
          evaluator&apos;s saved version, without unsaved changes.
        </Typography>

        {result && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            <Button
              size="small"
              variant="contained"
              disabled={promoting || !ended}
              onClick={async () => {
                // Without an evaluator there is nothing to confirm: say so.
                if (!normalizedTemplateId && !normalizedConfigId) {
                  handlePromote();
                  return;
                }
                await refreshPrices();
                setConfirming(true);
              }}
              data-testid="promote-preview-to-ranked-run"
            >
              {promoting ? "Creating ranked run..." : "Promote to ranked run"}
            </Button>
            <Link
              href={experimentsHref}
              underline="hover"
              variant="caption"
              data-testid="open-dataset-experiments-link"
            >
              Open dataset experiments
            </Link>
            <Link
              href={leaderboardsHref}
              underline="hover"
              variant="caption"
              data-testid="open-leaderboards-link"
            >
              View leaderboards
            </Link>
          </Stack>
        )}

        {promotedRun && (
          <Alert
            severity={
              promotedRun.progress?.stalled
                ? "warning"
                : SEVERITY[promotedRun.progress?.status] ?? "info"
            }
            variant="outlined"
            data-testid="promoted-ranked-run-confirmation"
            action={
              promotedRun.progress?.stalled ? (
                <Button
                  size="small"
                  color="inherit"
                  disabled={promoting}
                  onClick={() => handlePromote(promotedRun.id)}
                  data-testid="promoted-run-resume"
                >
                  Resume
                </Button>
              ) : null
            }
          >
            <Typography variant="caption">
              Created persisted experiment run
              {promotedRun.label ? ` ${promotedRun.label}` : ""}
              {promotedRun.id ? ` (${promotedRun.id})` : ""}
              {promotedRun.progress
                ? ` · ${runStateText(promotedRun.progress)}`
                : ""}
              {promotedRun.persistedScore != null
                ? ` · persisted score ${promotedRun.persistedScore}${
                    promotedRun.previewScore != null
                      ? ` (local preview score ${promotedRun.previewScore} was not copied)`
                      : ""
                  }`
                : promotedRun.previewScore != null
                  ? ` · local preview score (${promotedRun.previewScore}) is not persisted; ranked results use this experiment run's own persisted scores`
                  : " · ranked results use this experiment run's own persisted scores"}
              .{" "}
              {promotedRun.appUrl ? (
                <Link
                  href={promotedRun.appUrl}
                  underline="hover"
                  data-testid="promoted-run-view-link"
                >
                  View run
                </Link>
              ) : (
                <Link href={experimentsHref} underline="hover">
                  View in dataset experiments
                </Link>
              )}
              {" · "}
              <Link
                href={leaderboardsHref}
                underline="hover"
                data-testid="promoted-run-leaderboards-link"
              >
                View on leaderboards
              </Link>
            </Typography>
          </Alert>
        )}

        {promoteError && (
          <Alert
            severity="error"
            variant="outlined"
            data-testid="promote-preview-error"
          >
            <Typography variant="caption">{promoteError}</Typography>
          </Alert>
        )}
      </Stack>
      <ClosableDialog open={confirming} onClose={() => setConfirming(false)}>
        <DialogTitle>Promote to ranked run</DialogTitle>
        <DialogContent>
          <Typography variant="body2" data-testid="promote-confirm-text">
            {promoteConfirmText({ rowCount, model, datasetName, customPrices })}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirming(false)}>Cancel</Button>
          <Button
            variant="contained"
            color="primary"
            onClick={() => handlePromote()}
            data-testid="promote-confirm-go"
          >
            Score all rows
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Box>
  );
}

DatasetPreviewRankNotice.propTypes = {
  datasetId: PropTypes.string,
  datasetName: PropTypes.string,
  templateId: PropTypes.string,
  customEvalConfigId: PropTypes.string,
  projectId: PropTypes.string,
  result: PropTypes.object,
  mapping: PropTypes.object,
  columns: PropTypes.array,
  rowCount: PropTypes.number,
  // The judge each row is sent to; absent when no one model scores them.
  model: PropTypes.string,
  onPromoteToRankedRun: PropTypes.func,
};
