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
  if (customEvalConfigId) {
    return {
      evalConfigId: String(customEvalConfigId),
      projectId: projectId ? String(projectId) : null,
    };
  }
  if (!templateId) {
    return {
      evalConfigId: null,
      projectId: projectId ? String(projectId) : null,
    };
  }

  const configUrl = endpoints.project.createEvalTaskConfig();
  const listResp = await axios.get(configUrl, {
    params: { eval_template_id: templateId },
  });
  const existing = extractConfigList(listResp).find(
    (cfg) =>
      cfg &&
      cfg.id &&
      (!cfg.eval_template ||
        String(cfg.eval_template) === String(templateId)),
  );
  if (existing) {
    return {
      evalConfigId: String(existing.id),
      projectId: existing.project
        ? String(existing.project)
        : projectId
          ? String(projectId)
          : null,
    };
  }

  let resolvedProjectId = projectId ? String(projectId) : null;
  if (!resolvedProjectId) {
    const projectsResp = await axios.get(endpoints.project.listProjects(), {
      params: { project_type: "observe" },
    });
    const firstProject = extractProjectsList(projectsResp).find((p) => p?.id);
    resolvedProjectId = firstProject ? String(firstProject.id) : null;
  }

  if (resolvedProjectId) {
    const safeMapping =
      mapping && typeof mapping === "object" ? { ...mapping } : {};
    const createResp = await axios.post(configUrl, {
      project: resolvedProjectId,
      eval_template: templateId,
      name: datasetName
        ? `${datasetName} eval (${String(templateId).slice(0, 8)})`
        : `Dataset preview eval (${String(templateId).slice(0, 8)})`,
      mapping: safeMapping,
      config: { mapping: safeMapping },
      error_localizer: false,
    });
    const createdId =
      createResp?.data?.result?.id || createResp?.data?.id || null;
    if (createResp?.data?.status !== false && createdId) {
      return {
        evalConfigId: String(createdId),
        projectId: resolvedProjectId,
      };
    }
  }

  const unresolvedErr = new Error(
    "Could not resolve or create a workspace evaluation config for this template. Open Configure dataset task or Dataset Experiments to attach the evaluator.",
  );
  unresolvedErr.isSafeUserMessage = true;
  throw unresolvedErr;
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

  const previewScore = formatPreviewScore(result);
  const experimentsHref = `/dashboard/develop/${encodeURIComponent(datasetId)}?tab=experiments${
    templateId ? `&evalTemplateId=${encodeURIComponent(templateId)}` : ""
  }`;
  const taskPrefillHref = buildDatasetTaskCreateUrl({
    datasetId,
    datasetName: datasetName || "",
  });

  const handlePromote = async () => {
    setPromoting(true);
    setPromoteError(null);
    try {
      const resolved = onPromoteToRankedRun
        ? {
            evalConfigId: customEvalConfigId
              ? String(customEvalConfigId)
              : null,
            projectId: projectId ? String(projectId) : null,
          }
        : await resolveWorkspaceCustomEvalConfig({
            customEvalConfigId,
            templateId,
            projectId,
            datasetName,
            mapping,
          });

      const payload = {
        name: datasetName
          ? `${datasetName} ranked run`
          : `Dataset ${datasetId} ranked run`,
        dataset_id: datasetId,
        ...(datasetName ? { dataset_name: datasetName } : {}),
        ...(resolved.projectId ? { project: resolved.projectId } : {}),
        ...(resolved.evalConfigId ? { evals: [resolved.evalConfigId] } : {}),
        ...(mapping && Object.keys(mapping).length > 0
          ? { column_mapping: mapping }
          : {}),
        run_immediately: true,
      };

      if (onPromoteToRankedRun) {
        const created = await onPromoteToRankedRun({
          ...payload,
          templateId,
          customEvalConfigId: resolved.evalConfigId,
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
          evalConfigId: created?.evalConfigId || resolved.evalConfigId,
          templateId: templateId || null,
          progress,
          persistedScore: extractPersistedScore(created),
          previewScore,
        });
      } else {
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
          evalConfigId: resolved.evalConfigId,
          templateId: templateId || null,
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
