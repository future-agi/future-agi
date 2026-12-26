import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useRetryBuild } from "src/api/simulate-environments/retryBuild";
import { LogExcerpt } from "src/sections/simulate/components/logs";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { CONTINUABLE_DESIGN_CODES } from "src/pages/dashboard/harness/harnessShared";
import ViewerLock from "../components/ViewerLock";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { refusalText } from "./evals/refusalText";
import BuildMissingInputForm from "./BuildMissingInputForm";
import BuildPhaseTable from "./BuildPhaseTable";
import NewerVersionRetry from "./NewerVersionRetry";
import {
  BUILD_STEP_TOTAL,
  keptLine,
  phaseRows,
  spentLine,
  stopCase,
  stopSentence,
} from "./buildSteps";
import {
  FAILURE_ATTRIBUTION_COPY as C,
  WORKSPACE_COPY,
} from "./workspace.constants";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

const linkSx = {
  typography: "s3",
  fontWeight: 600,
  color: "text.primary",
  verticalAlign: "baseline",
};

function logOf(kind, publicFailure = null) {
  if (kind === "canceled") return C.canceledLog;
  if (publicFailure) {
    if (publicFailure.attribution === "platform_internal") return "";
    return publicFailure.message || "";
  }
  return "";
}

function badgeRoleFor(attribution) {
  if (attribution === "platform_internal") return "danger";
  if (attribution === "outside_scope") return "warning";
  return "neutral";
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

/**
 * @typedef {object} BuildStoppedStripProps
 * @property {string} [envId]
 * @property {import("src/generated/api-contracts/api.schemas").HarnessJobStatusApi} [status]
 * @property {import("./shell/workspaceShell.types").BuildStep} step
 * @property {import("src/generated/api-contracts/api.schemas").HarnessPublicFailureApi | null} [publicFailure]
 * @property {() => void} [onRetry]
 * @property {() => void} [onAnswer]
 * @property {{ tools?: number, tables?: number, scenarios?: number }} [counts]
 * @property {number} [credits]
 * @property {boolean} [readsAgent]
 * @property {boolean} [designApproved]
 * @property {string | null} [agentId]
 * @property {object | null} [buildLog]
 * @property {() => void} [onOpenLogs]
 * @property {{ id: string, triggerAgentVersion?: object | null, facts?: object | null } | null} [newerOffer]
 * @property {boolean} [providerImport]
 * @property {string | null} [newBuildHref]
 */

/** @param {BuildStoppedStripProps} props */
export default function BuildStoppedStrip({
  envId,
  status,
  step,
  publicFailure: publicFailureProp,
  onRetry: onRetryProp,
  onAnswer,
  counts,
  credits,
  readsAgent,
  designApproved,
  agentId,
  buildLog = null,
  onOpenLogs,
  newerOffer = null,
  providerImport = false,
  newBuildHref = null,
}) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef(null);
  useEffect(() => () => clearTimeout(copyTimerRef.current), []);

  const { canEdit } = useSimulationAccess();
  const retry = useRetryBuild(envId);
  const publicFailure = publicFailureProp ?? status?.public_failure ?? null;
  const attribution = publicFailure?.attribution || null;
  const actions = Array.isArray(publicFailure?.actions)
    ? publicFailure.actions
    : [];
  const kind = attribution || stopCase(status, step);
  const stageKind = stopCase({ ...status, public_failure: undefined }, step);
  const isNeedsInput = kind === "needsInput" && Boolean(status?.input_request);
  const failureSummary = status?.failure_summary || null;
  const retryFrom = status?.retry_from || null;
  const rawDetailText = logOf(kind, publicFailure);
  const hasDetails = Boolean(
    !isNeedsInput &&
      (rawDetailText || (attribution !== "platform_internal" && buildLog)),
  );
  const spent = spentLine(credits);

  const handleRetry = (options = undefined) => {
    if (onRetryProp) {
      onRetryProp(options);
      return;
    }
    retry.mutate(options, {
      onError: (error) =>
        enqueueSnackbar(refusalText(error, C.retryFailed), {
          variant: "error",
        }),
    });
  };

  const incidentRef =
    attribution === "platform_internal" && publicFailure?.incident_ref
      ? publicFailure.incident_ref
      : null;

  const handleCopyIncidentRef = async () => {
    if (!incidentRef) return;
    try {
      await navigator.clipboard?.writeText(incidentRef);
      setCopied(true);
      clearTimeout(copyTimerRef.current);
      copyTimerRef.current = setTimeout(() => setCopied(false), 2000);
    } catch {
      enqueueSnackbar("Couldn't copy the reference.", { variant: "error" });
    }
  };

  const isContinuableDesign = CONTINUABLE_DESIGN_CODES.includes(
    publicFailure?.code || status?.failure?.code,
  );
  const allowRetry = isContinuableDesign
    ? false
    : publicFailure
      ? attribution !== "outside_scope" && actions.includes("retry")
      : Boolean(retryFrom);
  const showCapabilityHint =
    providerImport && publicFailure?.code === "entrypoint_ambiguous";
  // Retry and resume reuse the stopped build's settings, so they would stop here again.
  const needsNewBuild = showCapabilityHint;
  const showRetry =
    !isNeedsInput && allowRetry && !newerOffer && !needsNewBuild;
  const showAnswer = Boolean(
    publicFailure && actions.includes("answer") && onAnswer,
  );
  const showWhatWeSupport = attribution === "outside_scope";
  const showToolShapes =
    !showWhatWeSupport &&
    (publicFailure?.code === "tool_not_bound" ||
      status?.failure?.cause === "tool_not_bound");

  const { label: retryLabel, tip: retryTip } = retryFrom
    ? retryCopyFor(retryFrom, readsAgent)
    : { label: C.retry.default, tip: "" };
  const badge = attribution
    ? { status: "stopped", role: badgeRoleFor(attribution), label: C.badge }
    : badgePropsFor(kind);

  const title = publicFailure
    ? publicFailure.title || C.titles[attribution] || C.titles.platform_internal
    : null;
  const message = publicFailure
    ? publicFailure.message || C.fallbacks[attribution] || ""
    : stopSentence(status, step);
  const secondarySx = {
    color: "text.primary",
    borderColor: "divider",
    flexShrink: 0,
  };
  const showCodeCallout = Boolean(
    !isNeedsInput &&
      attribution !== "platform_internal" &&
      failureSummary &&
      (failureSummary.owner === "agent_code" ||
        failureSummary.owner === "agent_config" ||
        failureSummary.code === "node_native_addon_unsupported") &&
      (failureSummary.message ||
        failureSummary.evidence_excerpt ||
        failureSummary.action_hint),
  );
  const hasMidPipelineResume = Boolean(retryFrom && retryFrom !== "start");
  const showStartOver =
    !isNeedsInput &&
    hasMidPipelineResume &&
    allowRetry &&
    !newerOffer &&
    !needsNewBuild;
  const answerVariant = showRetry ? "outlined" : "contained";
  const startOverVariant = showCodeCallout ? "contained" : "outlined";
  const retryVariant = showCodeCallout ? "outlined" : "contained";

  const metaParts = [
    step && !needsNewBuild
      ? keptLine(step, counts, { designApproved, retryFrom })
      : "",
    spent,
  ]
    .filter(Boolean)
    .join(" ");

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
            {title && (
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                {title}
              </Typography>
            )}
            {message && (
              <Typography
                sx={{
                  typography: "s2",
                  color: title ? "text.secondary" : "text.primary",
                  mt: title ? 0.25 : 0,
                }}
              >
                {message}
                {showCapabilityHint && (
                  <>
                    {" "}
                    {C.capabilityHint.before}
                    <Box
                      component="span"
                      sx={{ fontWeight: 600, color: "text.primary" }}
                    >
                      {C.capabilityHint.field}
                    </Box>
                    {C.capabilityHint.after}
                  </>
                )}
              </Typography>
            )}
            <Stack
              direction="row"
              alignItems="center"
              flexWrap="wrap"
              gap={1}
              sx={{ mt: 0.5 }}
            >
              {incidentRef && (
                <Box
                  component="span"
                  data-testid="incident-ref-chip"
                  sx={{
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 0.5,
                    px: 0.75,
                    py: 0.125,
                    borderRadius: "4px",
                    border: "1px solid",
                    borderColor: "divider",
                    bgcolor: "action.hover",
                  }}
                >
                  <Typography
                    component="span"
                    sx={{
                      typography: "s3",
                      fontFamily: MONO,
                      color: "text.primary",
                    }}
                  >
                    {incidentRef}
                  </Typography>
                  <Tooltip title={copied ? C.copiedRef : C.copyRef} arrow>
                    <IconButton
                      size="small"
                      aria-label={
                        copied ? C.copiedRef : `${C.copyRef} ${incidentRef}`
                      }
                      onClick={handleCopyIncidentRef}
                      sx={{ p: 0.25, color: "text.secondary" }}
                    >
                      <Iconify
                        icon={
                          copied
                            ? "solar:check-circle-linear"
                            : "solar:copy-linear"
                        }
                        width={12}
                      />
                    </IconButton>
                  </Tooltip>
                </Box>
              )}
              {(showWhatWeSupport || showToolShapes) && (
                <Link
                  href={showToolShapes ? C.toolShapesHref : C.whatWeSupportHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  underline="hover"
                  sx={linkSx}
                >
                  {showToolShapes ? C.toolShapes : C.whatWeSupport}
                </Link>
              )}
              {(metaParts || hasDetails) && (
                <Typography
                  component="div"
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  {metaParts}
                  {hasDetails && (
                    <>
                      {metaParts ? " · " : ""}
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
              )}
            </Stack>
          </Box>
          {stageKind === "checks" &&
            agentId &&
            attribution !== "platform_internal" && (
              <Button
                size="small"
                variant="outlined"
                href={`${CONNECTED_AGENTS_PATH}/${agentId}`}
                sx={secondarySx}
              >
                {C.checkConnection}
              </Button>
            )}
          {showAnswer && (
            <Button
              size="small"
              variant={answerVariant}
              color="primary"
              onClick={onAnswer}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              {C.answerQuestion}
            </Button>
          )}
          {needsNewBuild && newBuildHref && (
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
              <span>
                <Button
                  size="small"
                  variant="contained"
                  color="primary"
                  disabled={!canEdit}
                  href={newBuildHref}
                  sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                >
                  {C.newBuild}
                </Button>
              </span>
            </ViewerLock>
          )}
          {showStartOver && (
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
              <span>
                <Button
                  size="small"
                  variant={startOverVariant}
                  color="primary"
                  disabled={!canEdit || retry.isPending}
                  onClick={() => handleRetry({ startOver: true })}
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
          {showRetry && (
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.retry}>
              <Tooltip arrow title={canEdit ? retryTip : ""}>
                <span>
                  <Button
                    size="small"
                    variant={retryVariant}
                    color="primary"
                    disabled={!canEdit || retry.isPending}
                    onClick={() => handleRetry()}
                    startIcon={
                      <Iconify icon="solar:refresh-linear" width={13} />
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

        {newerOffer && !isNeedsInput && (
          <NewerVersionRetry
            envId={envId}
            offer={newerOffer}
            canEdit={canEdit}
          />
        )}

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

        {step && (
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
        )}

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
              log={attribution === "platform_internal" ? null : buildLog}
              defaultOpen
              onViewAll={onOpenLogs}
              fallbackText={rawDetailText || null}
              fallbackHeading={
                step
                  ? C.logTitle(step.label, step.no, BUILD_STEP_TOTAL)
                  : C.badge
              }
            />
          </Box>
        </Collapse>
      </Box>
    </Box>
  );
}

BuildStoppedStrip.propTypes = {
  envId: PropTypes.string,
  publicFailure: PropTypes.shape({
    attribution: PropTypes.oneOf([
      "outside_scope",
      "user_actionable",
      "platform_internal",
    ]),
    code: PropTypes.string,
    title: PropTypes.string,
    message: PropTypes.string,
    fields: PropTypes.object,
    actions: PropTypes.arrayOf(PropTypes.string),
    incident_ref: PropTypes.string,
    charge_waived: PropTypes.bool,
    retryable: PropTypes.bool,
  }),
  onRetry: PropTypes.func,
  onAnswer: PropTypes.func,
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
    public_failure: PropTypes.object,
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
      person_message: PropTypes.string,
      details: PropTypes.object,
    }),
  }),
  step: PropTypes.shape({
    no: PropTypes.number.isRequired,
    phase: PropTypes.string,
    stage: PropTypes.string,
    label: PropTypes.string.isRequired,
  }),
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
  newerOffer: PropTypes.shape({
    id: PropTypes.string.isRequired,
    triggerAgentVersion: PropTypes.object,
    facts: PropTypes.object,
  }),
  providerImport: PropTypes.bool,
  newBuildHref: PropTypes.string,
};
