import React, { useState } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Button, Link, Stack, Typography } from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  buildDatasetTaskCreateUrl,
  EVAL_TASK_DATASET_SOURCE_URL,
  normalizeDatasetProgress,
} from "src/sections/tasks/datasetSourceApi";

function normalizeId(val) {
  if (val === undefined || val === null) return null;
  const trimmed = String(val).trim();
  return trimmed || null;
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
    resultData.score ??
    resultData.persisted_score ??
    resultData.progress?.score ??
    null;
  return formatScoreValue(candidate);
}

function extractConfigList(resp) {
  const raw = resp?.data?.result ?? resp?.data?.results ?? resp?.data;
  return Array.isArray(raw) ? raw : [];
}

function extractProjectsList(resp) {
  const raw = resp?.data?.result?.projects ?? resp?.data?.result ?? resp?.data;
  return Array.isArray(raw) ? raw : [];
}

/**
 * Resolve an existing workspace CustomEvalConfig for `templateId`, or create
 * one in an accessible workspace project so `/tracer/eval-task/dataset-source/`
 * receives a valid CustomEvalConfig UUID instead of a template UUID.
 */
async function resolveWorkspaceCustomEvalConfig({
  customEvalConfigId,
  templateId,
  projectId,
  datasetName,
  mapping,
}) {
  const normalizedConfigId = normalizeId(customEvalConfigId);
  const normalizedProjectId = normalizeId(projectId);
  if (normalizedConfigId) {
    return {
      evalConfigId: normalizedConfigId,
      projectId: normalizedProjectId,
    };
  }

  const normalizedTemplateId = normalizeId(templateId);
  if (!normalizedTemplateId) {
    throw createSafePromotionError(
      "Cannot promote preview to a ranked run without an evaluation template or workspace evaluation config. Open Configure dataset task or Dataset Experiments to attach an evaluator first.",
    );
  }

  const configUrl = endpoints.project.createEvalTaskConfig();
  const listResp = await axios.get(configUrl, {
    params: { eval_template_id: normalizedTemplateId },
  });
  const existing = extractConfigList(listResp).find(
    (cfg) =>
      cfg &&
      normalizeId(cfg.id) &&
      (!cfg.eval_template ||
        normalizeId(cfg.eval_template) === normalizedTemplateId),
  );
  if (existing) {
    return {
      evalConfigId: normalizeId(existing.id),
      projectId: normalizeId(existing.project) || normalizedProjectId,
    };
  }

  let resolvedProjectId = normalizedProjectId;
  if (!resolvedProjectId) {
    const projectsResp = await axios.get(endpoints.project.listProjects(), {
      params: { project_type: "observe" },
    });
    const firstProject = extractProjectsList(projectsResp).find((p) =>
      normalizeId(p?.id),
    );
    resolvedProjectId = firstProject ? normalizeId(firstProject.id) : null;
  }

  if (resolvedProjectId) {
    const safeMapping =
      mapping && typeof mapping === "object" ? { ...mapping } : {};
    const createResp = await axios.post(configUrl, {
      project: resolvedProjectId,
      eval_template: normalizedTemplateId,
      name: datasetName
        ? `${datasetName} eval (${normalizedTemplateId.slice(0, 8)})`
        : `Dataset preview eval (${normalizedTemplateId.slice(0, 8)})`,
      mapping: safeMapping,
      config: { mapping: safeMapping },
      error_localizer: false,
    });
    const createdId = normalizeId(
      createResp?.data?.result?.id ?? createResp?.data?.id,
    );
    if (createResp?.data?.status !== false && createdId) {
      return {
        evalConfigId: createdId,
        projectId: resolvedProjectId,
      };
    }
  }

  throw createSafePromotionError(
    "Could not resolve or create a workspace evaluation config for this template. Open Configure dataset task or Dataset Experiments to attach the evaluator.",
  );
}

/**
 * Explains that DatasetTestMode preview output is local/ephemeral (not ranked
 * on leaderboards) and promotes to a new persisted dataset-sourced task using
 * a resolved workspace CustomEvalConfig id, reporting the real persisted task
 * response separately from the unpersisted local preview score.
 */
export default function DatasetPreviewRankNotice({
  datasetId,
  datasetName,
  templateId,
  customEvalConfigId,
  projectId,
  result,
  mapping,
  onPromoteToRankedRun,
}) {
  const [promoting, setPromoting] = useState(false);
  const [promotedRun, setPromotedRun] = useState(null);
  const [promoteError, setPromoteError] = useState(null);

  if (!datasetId) return null;

  const normalizedTemplateId = normalizeId(templateId);
  const previewScore = formatPreviewScore(result);
  const experimentsHref = `/dashboard/develop/${encodeURIComponent(datasetId)}?tab=experiments${
    normalizedTemplateId
      ? `&evalTemplateId=${encodeURIComponent(normalizedTemplateId)}`
      : ""
  }`;
  const taskPrefillHref = buildDatasetTaskCreateUrl({
    datasetId,
    datasetName: datasetName || "",
  });

  const handlePromote = async () => {
    setPromoting(true);
    setPromoteError(null);
    setPromotedRun(null);
    try {
      const normalizedConfigId = normalizeId(customEvalConfigId);
      const normalizedProjectId = normalizeId(projectId);

      const resolved = onPromoteToRankedRun
        ? {
            evalConfigId: normalizedConfigId,
            projectId: normalizedProjectId,
          }
        : await resolveWorkspaceCustomEvalConfig({
            customEvalConfigId: normalizedConfigId,
            templateId: normalizedTemplateId,
            projectId: normalizedProjectId,
            datasetName,
            mapping,
          });

      const resolvedEvalConfigId = normalizeId(resolved?.evalConfigId);
      const resolvedProjectId = normalizeId(resolved?.projectId);

      if (onPromoteToRankedRun) {
        if (!resolvedEvalConfigId && !normalizedTemplateId) {
          throw createSafePromotionError(
            "Cannot promote preview to a ranked run without an evaluation template or workspace evaluation config. Open Configure dataset task or Dataset Experiments to attach an evaluator first.",
          );
        }
        const payload = {
          name: datasetName
            ? `${datasetName} ranked run`
            : `Dataset ${datasetId} ranked run`,
          dataset_id: datasetId,
          ...(datasetName ? { dataset_name: datasetName } : {}),
          ...(resolvedProjectId ? { project: resolvedProjectId } : {}),
          ...(resolvedEvalConfigId ? { evals: [resolvedEvalConfigId] } : {}),
          ...(mapping && Object.keys(mapping).length > 0
            ? { column_mapping: mapping }
            : {}),
          run_immediately: true,
        };
        const created = await onPromoteToRankedRun({
          ...payload,
          templateId: normalizedTemplateId,
          customEvalConfigId: resolvedEvalConfigId,
          previewScore,
          previewResult: result,
        });
        const progress =
          created?.progress && typeof created.progress === "object"
            ? normalizeDatasetProgress(created.progress)
            : null;
        setPromotedRun({
          id: created?.id || created?.task_id || created?.run_id || null,
          datasetId,
          evalConfigId: created?.evalConfigId || resolvedEvalConfigId,
          templateId: normalizedTemplateId,
          progress,
          persistedScore: extractPersistedScore(created),
          previewScore,
        });
      } else {
        if (!resolvedEvalConfigId) {
          throw createSafePromotionError(
            "Cannot promote preview to a ranked run without a workspace evaluation config. Open Configure dataset task or Dataset Experiments to attach an evaluator first.",
          );
        }
        const evals = [resolvedEvalConfigId];
        const payload = {
          name: datasetName
            ? `${datasetName} ranked run`
            : `Dataset ${datasetId} ranked run`,
          dataset_id: datasetId,
          ...(datasetName ? { dataset_name: datasetName } : {}),
          ...(resolvedProjectId ? { project: resolvedProjectId } : {}),
          evals,
          ...(mapping && Object.keys(mapping).length > 0
            ? { column_mapping: mapping }
            : {}),
          run_immediately: true,
        };
        if (!Array.isArray(payload.evals) || payload.evals.length === 0) {
          throw createSafePromotionError(
            "Cannot promote preview to a ranked run without a workspace evaluation config. Open Configure dataset task or Dataset Experiments to attach an evaluator first.",
          );
        }
        const resp = await axios.post(EVAL_TASK_DATASET_SOURCE_URL, payload);
        if (resp?.data?.status === false) {
          throw new Error("Could not create a persisted ranked run.");
        }
        const resultData = resp?.data?.result || {};
        const createdId =
          resultData.id || resultData.task_id || resultData.run_id || null;
        const progress =
          resultData.progress && typeof resultData.progress === "object"
            ? normalizeDatasetProgress(resultData.progress)
            : null;
        setPromotedRun({
          id: createdId,
          datasetId,
          evalConfigId: resolvedEvalConfigId,
          templateId: normalizedTemplateId,
          progress,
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
              "Could not promote preview to a ranked run. Open Dataset Experiments to run it directly.",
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
          Promoting creates and runs a new persisted dataset task; local preview
          scores are not copied to leaderboards.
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
              href={taskPrefillHref}
              underline="hover"
              variant="caption"
              data-testid="open-dataset-task-link"
            >
              Configure dataset task
            </Link>
          </Stack>
        )}

        {promotedRun && (
          <Alert
            severity="success"
            variant="outlined"
            data-testid="promoted-ranked-run-confirmation"
          >
            <Typography variant="caption" component="span">
              Persisted dataset task started for{" "}
              <strong>{datasetName || promotedRun.datasetId}</strong>
              {promotedRun.evalConfigId
                ? ` (eval config ${promotedRun.evalConfigId}${
                    promotedRun.templateId
                      ? `, template ${promotedRun.templateId}`
                      : ""
                  })`
                : promotedRun.templateId
                  ? ` (template ${promotedRun.templateId})`
                  : ""}
              {promotedRun.progress
                ? ` · status ${promotedRun.progress.status} (${promotedRun.progress.scoredRows}/${promotedRun.progress.totalRows} rows scored)`
                : ""}
              {promotedRun.persistedScore != null
                ? ` · persisted score ${promotedRun.persistedScore}`
                : promotedRun.previewScore != null
                  ? ` · local preview score (${promotedRun.previewScore}) is not persisted; ranked results use this task run's own persisted scores`
                  : " · ranked results use this task run's own persisted scores"}
              .{" "}
              {promotedRun.id ? (
                <Link
                  href={`/dashboard/tasks/${encodeURIComponent(promotedRun.id)}`}
                  underline="hover"
                >
                  View run
                </Link>
              ) : (
                <Link href={experimentsHref} underline="hover">
                  View in dataset experiments
                </Link>
              )}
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
  onPromoteToRankedRun: PropTypes.func,
};
