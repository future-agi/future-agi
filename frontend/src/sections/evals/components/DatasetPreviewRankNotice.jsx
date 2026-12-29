import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Link, Stack, Typography } from "@mui/material";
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
  };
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
  onPromoteToRankedRun,
}) {
  const [promoting, setPromoting] = useState(false);
  const [promotedRun, setPromotedRun] = useState(null);
  const [promoteError, setPromoteError] = useState(null);

  if (!datasetId) return null;

  const normalizedTemplateId = normalizeId(templateId);
  const normalizedConfigId = normalizeId(customEvalConfigId);
  const previewScore = formatPreviewScore(result);
  const experimentsHref = `/dashboard/develop/${encodeURIComponent(datasetId)}?tab=experiments${
    normalizedTemplateId
      ? `&evalTemplateId=${encodeURIComponent(normalizedTemplateId)}`
      : ""
  }`;
  const leaderboardsHref = paths.dashboard.leaderboards;

  const handlePromote = async () => {
    setPromoting(true);
    setPromoteError(null);
    setPromotedRun(null);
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
      setPromoteError(
        err?.isSafeUserMessage && typeof err.message === "string"
          ? err.message
          : getSafeActionErrorMessage(
              err,
              "Could not promote preview to a ranked experiment run. Open Dataset Experiments to run it directly.",
            ),
      );
    } finally {
      setPromoting(false);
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
          Promoting creates and runs a new persisted experiment run on this
          dataset so leaderboards can rank it; local preview scores are not
          copied to leaderboards.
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
              disabled={promoting}
              onClick={handlePromote}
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
            severity="success"
            variant="outlined"
            data-testid="promoted-ranked-run-confirmation"
          >
            <Typography variant="caption">
              Created persisted experiment run
              {promotedRun.label ? ` ${promotedRun.label}` : ""}
              {promotedRun.id ? ` (${promotedRun.id})` : ""}
              {promotedRun.progress
                ? ` · status ${promotedRun.progress.status} (${promotedRun.progress.scoredRows}/${promotedRun.progress.totalRows} rows scored)`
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
  onPromoteToRankedRun: PropTypes.func,
};
