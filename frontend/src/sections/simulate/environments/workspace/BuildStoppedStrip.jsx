import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Collapse,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { useRetryBuild } from "src/api/simulate-environments/retryBuild";
import { LogExcerpt } from "src/sections/simulate/components/logs";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import ViewerLock from "../components/ViewerLock";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { refusalText } from "./evals/refusalText";
import BuildMissingInputForm from "./BuildMissingInputForm";
import BuildPhaseTable from "./BuildPhaseTable";
import {
  BUILD_STEP_TOTAL,
  keptLine,
  phaseRows,
  spentLine,
  stopCase,
  stopSentence,
} from "./buildSteps";
import { BUILD_STOPPED_COPY as C, WORKSPACE_COPY } from "./workspace.constants";

const linkSx = {
  typography: "s3",
  fontWeight: 600,
  color: "text.primary",
  verticalAlign: "baseline",
};

function logOf(kind, failure) {
  if (kind === "canceled") return C.canceledLog;
  return [failure?.stage, failure?.code, failure?.message]
    .filter(Boolean)
    .join("\n");
}

function retryCopyFor(retryFrom, readsAgent) {
  if (retryFrom === "world")
    return { label: C.retry.world, tip: C.retryTip.world };
  if (retryFrom === "scenarios")
    return { label: C.retry.scenarios, tip: C.retryTip.scenarios };
  if (retryFrom === "validation")
    return { label: C.retry.validation, tip: C.retryTip.validation };
  if (retryFrom === "checks")
    return { label: C.retry.checks, tip: C.retryTip.checks };
  return {
    label: C.retry.start(readsAgent),
    tip: C.retryTip.start(readsAgent),
  };
}

function badgePropsFor(kind) {
  if (kind === "needsInput") {
    return {
      status: "needs_input",
      role: "warning",
      label: C.needsInputBadge,
    };
  }
  if (kind === "agentCode") {
    return {
      status: "failed",
      role: "danger",
      label: C.agentCodeBadge,
    };
  }
  if (kind === "agentConfig") {
    return {
      status: "failed",
      role: "warning",
      label: C.agentConfigBadge,
    };
  }
  return {
    status: "stopped",
    role: "neutral",
    label: C.badge,
  };
}

export default function BuildStoppedStrip({
  envId,
  status,
  step,
  counts,
  credits,
  readsAgent,
  designApproved,
  agentId,
  buildLog = null,
  onOpenLogs,
}) {
  const [open, setOpen] = useState(false);
  const { canEdit } = useSimulationAccess();
  const retry = useRetryBuild(envId);
  const kind = stopCase(status, step);
  const isNeedsInput = kind === "needsInput" && Boolean(status?.input_request);
  const failure = status?.failure;
  const failureSummary = status?.failure_summary || null;
  const retryFrom = status?.retry_from || null;
  const rawDetailText = logOf(kind, failure);
  const hasDetails = Boolean(!isNeedsInput && (rawDetailText || buildLog));
  const spent = spentLine(credits);
  const onRetry = (options = undefined) =>
    retry.mutate(options, {
      onError: (error) =>
        enqueueSnackbar(refusalText(error, C.retryFailed), {
          variant: "error",
        }),
    });
  const { label: retryLabel, tip: retryTip } = retryCopyFor(
    retryFrom,
    readsAgent,
  );
  const badge = badgePropsFor(kind);
  const secondarySx = {
    color: "text.primary",
    borderColor: "divider",
    flexShrink: 0,
  };
  const showCodeCallout = Boolean(
    !isNeedsInput &&
      failureSummary &&
      (failureSummary.owner === "agent_code" ||
        failureSummary.owner === "agent_config") &&
      (failureSummary.message ||
        failureSummary.evidence_excerpt ||
        failureSummary.action_hint),
  );
  const hasMidPipelineResume = Boolean(retryFrom && retryFrom !== "start");

  return (
    <Box sx={{ px: 2, pt: 1.5, flexShrink: 0 }}>
      <Box
        data-testid="build-stop-strip"
        data-case={kind}
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
          overflow: "hidden",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          gap={1.5}
          sx={{ px: 2, py: 1.25 }}
        >
          <Box sx={{ flexShrink: 0, alignSelf: "flex-start", pt: "1px" }}>
            <StatusBadge
              status={badge.status}
              role={badge.role}
              variant="badge"
              label={badge.label}
            />
          </Box>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography sx={{ typography: "s2", color: "text.primary" }}>
              {stopSentence(status, step)}
            </Typography>
            <Typography
              component="div"
              sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}
            >
              {[keptLine(step, counts, { designApproved, retryFrom }), spent]
                .filter(Boolean)
                .join(" ")}
              {hasDetails && (
                <>
                  {" · "}
                  <Link
                    component="button"
                    type="button"
                    underline="hover"
                    aria-expanded={open}
                    onClick={() => setOpen((value) => !value)}
                    sx={linkSx}
                  >
                    {open ? C.hideDetails : C.showDetails}
                  </Link>
                </>
              )}
            </Typography>
          </Box>
          {kind === "checks" && agentId && (
            <Button
              size="small"
              variant="outlined"
              href={`${CONNECTED_AGENTS_PATH}/${agentId}`}
              sx={secondarySx}
            >
              {C.checkConnection}
            </Button>
          )}
          {!isNeedsInput && hasMidPipelineResume && (
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
              <span>
                <Button
                  size="small"
                  variant={showCodeCallout ? "contained" : "outlined"}
                  color="primary"
                  disabled={!canEdit || retry.isPending}
                  onClick={() => onRetry({ startOver: true })}
                  sx={
                    showCodeCallout
                      ? { flexShrink: 0, whiteSpace: "nowrap" }
                      : secondarySx
                  }
                >
                  {C.startOver}
                </Button>
              </span>
            </ViewerLock>
          )}
          {!isNeedsInput && retryFrom && (
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
              <Tooltip arrow title={canEdit ? retryTip : ""}>
                <span>
                  <Button
                    size="small"
                    variant={showCodeCallout ? "outlined" : "contained"}
                    color="primary"
                    disabled={!canEdit || retry.isPending}
                    onClick={() => onRetry()}
                    startIcon={
                      <Iconify icon="solar:refresh-linear" width={14} />
                    }
                    sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                  >
                    {retryLabel}
                  </Button>
                </span>
              </Tooltip>
            </ViewerLock>
          )}
        </Stack>

        {showCodeCallout && (
          <Box
            data-testid="build-agent-code-issue"
            sx={{
              borderTop: "1px solid",
              borderColor: "divider",
              px: 2,
              py: 1.25,
              bgcolor: "surface.s3",
            }}
          >
            <Stack spacing={0.75}>
              {failureSummary.message && (
                <Typography sx={{ typography: "s2", color: "text.primary" }}>
                  {failureSummary.message}
                </Typography>
              )}
              {failureSummary.evidence_excerpt && (
                <Box
                  component="pre"
                  sx={{
                    m: 0,
                    p: 1.25,
                    borderRadius: "6px",
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: "background.paper",
                    color: "text.primary",
                    fontFamily: "monospace",
                    typography: "s3",
                    whiteSpace: "pre-wrap",
                    wordBreak: "break-word",
                    overflowX: "auto",
                  }}
                >
                  {failureSummary.evidence_excerpt}
                </Box>
              )}
              {failureSummary.action_hint && (
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  {failureSummary.action_hint}
                </Typography>
              )}
            </Stack>
          </Box>
        )}

        <BuildPhaseTable
          rows={phaseRows(step, {
            stopped: true,
            pausedForInput: isNeedsInput,
            kept: retryFrom === "checks",
            retryFrom,
            readsAgent,
            counts,
          })}
        />

        {isNeedsInput && (
          <BuildMissingInputForm
            envId={envId}
            inputRequest={status.input_request}
            resumeFrom={retryFrom}
            canEdit={canEdit}
          />
        )}

        <Collapse in={open && hasDetails} unmountOnExit>
          <Box
            sx={{
              borderTop: "1px solid",
              borderColor: "divider",
              px: 2,
              py: 1.25,
            }}
          >
            <LogExcerpt
              log={buildLog}
              defaultOpen
              onViewAll={onOpenLogs}
              fallbackText={rawDetailText || null}
              fallbackHeading={C.logTitle(
                step.label,
                step.no,
                BUILD_STEP_TOTAL,
              )}
            />
          </Box>
        </Collapse>
      </Box>
    </Box>
  );
}

BuildStoppedStrip.propTypes = {
  envId: PropTypes.string.isRequired,
  status: PropTypes.shape({
    state: PropTypes.string,
    stage: PropTypes.string,
    retry_from: PropTypes.oneOf([
      "start",
      "world",
      "scenarios",
      "validation",
      "checks",
      null,
    ]),
    input_request: PropTypes.object,
    checkpoint: PropTypes.object,
    failure_summary: PropTypes.shape({
      owner: PropTypes.string,
      title: PropTypes.string,
      message: PropTypes.string,
      action_hint: PropTypes.string,
      evidence_excerpt: PropTypes.string,
      cause: PropTypes.string,
      code: PropTypes.string,
    }),
    failure: PropTypes.shape({
      domain: PropTypes.string,
      stage: PropTypes.string,
      code: PropTypes.string,
      cause: PropTypes.string,
      message: PropTypes.string,
    }),
  }),
  step: PropTypes.shape({
    no: PropTypes.number.isRequired,
    phase: PropTypes.string,
    stage: PropTypes.string,
    label: PropTypes.string.isRequired,
  }).isRequired,
  counts: PropTypes.shape({
    tools: PropTypes.number,
    tables: PropTypes.number,
    scenarios: PropTypes.number,
  }),
  credits: PropTypes.number,
  readsAgent: PropTypes.bool,
  designApproved: PropTypes.bool,
  agentId: PropTypes.string,
  buildLog: PropTypes.object,
  onOpenLogs: PropTypes.func,
};
