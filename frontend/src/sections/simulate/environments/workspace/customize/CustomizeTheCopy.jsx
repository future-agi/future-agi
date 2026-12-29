import PropTypes from "prop-types";
import { useCallback, useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  IconButton,
  LinearProgress,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { ConfirmDialog } from "src/components/custom-dialog";
import { paths } from "src/routes/paths";
import { cancelHarnessJob } from "src/api/harness/harness";
import { continueHarnessCustomization } from "src/api/harness/releases";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import {
  errorMessage,
  terminalStages,
} from "src/pages/dashboard/harness/harnessShared";
import {
  APPLYING_SOURCES_STAGE,
  SOURCE_REVIEW_STAGES,
} from "../../myEnvironments.constants";
import ChatSplitPane from "../../components/ChatSplitPane";
import BuilderConsole from "../../buildEnvironment/console/BuilderConsole";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { designApproved } from "../../design/designQuestion";
import { designValidationProgress } from "src/api/simulate-environments/conversationProjection";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import { resolveSourceReviewState } from "../designReview/designReview.utils";
import { WORKSPACE_COPY } from "../workspace.constants";
import SourceReviewDesign from "../../design/SourceReviewDesign";
import SourceReviewPanel from "../sources/SourceReviewPanel";

const titleOf = (name = "") =>
  name.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

function BriefRow({ label, children }) {
  return (
    <Stack
      direction="row"
      spacing={2}
      sx={{ px: 1.5, py: 1, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Typography
        sx={{
          typography: "s1",
          color: "text.secondary",
          width: 120,
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Typography sx={{ typography: "s1", minWidth: 0 }}>{children}</Typography>
    </Stack>
  );
}
BriefRow.propTypes = {
  label: PropTypes.string.isRequired,
  children: PropTypes.node,
};

/**
 * Customize a copy — its design (env-world-customize-design). The builder starts from the
 * ready world and adds the person's change in the chat on the left; nothing is sealed until
 * they approve there. Once it is sealed, the copy is the organization's own ready environment,
 * used with an agent like any other.
 */
export default function CustomizeTheCopy({ jobId, job, chat }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { canEdit } = useSimulationAccess();
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const info = job?.job || {};
  const metadata = info.metadata || {};
  const customization = metadata.customization || {};
  const source = customization.source || {};
  const result = metadata.customization_result || null;
  // The job read carries its state and failure under status, beside the job's details.
  const status = job?.status || {};
  const state = status.state || "queued";
  const finished = terminalStages.has(state);
  // Paused on a question nobody answered: the design waits, kept, for Continue.
  const parked = state === "parked";
  const approved = designApproved(job?.conversation);
  const canRecover =
    state === "failed" && metadata.customization_can_continue === true;
  const validation = designValidationProgress(job?.conversation);
  const showValidation =
    !finished && !parked && state !== "queued" && validation;
  const validationCount =
    validation?.total > 0
      ? Math.min(validation.total, Math.max(0, validation.completed || 0))
      : 0;
  const sourceTitle = titleOf(source.environment_name);
  const sourceReviewId =
    metadata.source_review?.id || metadata.source_review_id;
  const reviewingSources =
    Boolean(sourceReviewId) && SOURCE_REVIEW_STAGES.includes(status.stage);
  const sourceReviewQuery = useEnvironmentSourceReview(
    reviewingSources ? sourceReviewId : null,
  );
  const [sourcePanelState, setSourcePanelState] = useState(null);
  const onSourcePanelState = useCallback(
    (next) => setSourcePanelState(next),
    [],
  );
  const prevSourceState = useRef(sourceReviewQuery.data?.state);
  useEffect(() => {
    const next = sourceReviewQuery.data?.state;
    const prev = prevSourceState.current;
    prevSourceState.current = next;
    if (
      reviewingSources &&
      prev &&
      next &&
      next !== prev &&
      (["reading", "accepting"].includes(prev) ||
        ["cancelled", "expired"].includes(next))
    ) {
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(jobId) });
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
    }
  }, [reviewingSources, sourceReviewQuery.data?.state, queryClient, jobId]);
  const sourceReviewState = reviewingSources
    ? resolveSourceReviewState({
        sourceReview: sourceReviewQuery.data,
        sourceLoadFailed: sourceReviewQuery.isError,
        jobSourceReview: metadata.source_review,
        jobStage: status.stage,
        panelState:
          sourcePanelState?.reviewId === sourceReviewId
            ? sourcePanelState
            : null,
      })
    : null;
  // The job stays "provisioning" while the builder designs, which reads as nothing
  // happening: show the conversation's state until the job ends.
  const shownState =
    finished || parked
      ? state
      : sourceReviewState
        ? sourceReviewState.headerStatus
        : chat?.waiting
          ? "needs_input"
          : chat?.running || chat?.inFlight
            ? "in_progress"
            : state;
  const shownLabel =
    !finished && !parked && sourceReviewState?.headerLabel
      ? sourceReviewState.headerLabel
      : undefined;
  const cancel = useMutation({
    meta: { errorHandled: true },
    mutationFn: () => cancelHarnessJob(jobId),
    onSuccess: () => navigate(paths.dashboard.simulate.environments.root),
    onError: (error) =>
      enqueueSnackbar(errorMessage(error), { variant: "error" }),
  });
  const resume = useMutation({
    meta: { errorHandled: true },
    mutationFn: () => continueHarnessCustomization(jobId),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: harnessJobKeys.detail(jobId) }),
    onError: (error) =>
      enqueueSnackbar(errorMessage(error), { variant: "error" }),
  });
  const openCopy = () =>
    navigate(
      `${paths.dashboard.simulate.environments.root}?build=${encodeURIComponent(
        `world:${result.environment_release_id}:start`,
      )}`,
    );

  return (
    <Box sx={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{
          px: 2,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <IconButton
          size="small"
          aria-label="Back to environments"
          onClick={() => navigate(paths.dashboard.simulate.environments.root)}
        >
          <Iconify icon="solar:alt-arrow-left-linear" width={14} />
        </IconButton>
        <Typography noWrap sx={{ typography: "m1", minWidth: 0 }}>
          {`${sourceTitle || "Ready environment"} · copy`}
        </Typography>
        <StatusBadge status={shownState} label={shownLabel} />
        <Box flex={1} />
        {/* A finished copy has nothing left to stop. */}
        {!finished && (
          <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.cancel}>
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              disabled={cancel.isPending || !canEdit}
              onClick={() => setConfirmingCancel(true)}
              startIcon={<Iconify icon="solar:stop-circle-linear" width={14} />}
            >
              Cancel build
            </Button>
          </ViewerLock>
        )}
      </Stack>
      <ConfirmDialog
        open={confirmingCancel}
        onClose={() => setConfirmingCancel(false)}
        title="Stop building this copy?"
        content="It will be cancelled and no copy will be made. The ready environment stays as it was."
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={finished}
            onClick={() => {
              setConfirmingCancel(false);
              cancel.mutate();
            }}
          >
            Stop building
          </Button>
        }
      />
      {reviewingSources ? (
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2 }}>
          <SourceReviewDesign
            requirements={metadata.design?.requirements || customization.change}
            modality={metadata.design?.modality}
            review={
              <SourceReviewPanel
                compact
                reviewId={sourceReviewId}
                ownerId={jobId}
                canEdit={canEdit && !finished}
                acceptLabel="Approve sources and customize copy"
                onApprovalStateChange={onSourcePanelState}
                serverApplying={Boolean(
                  metadata.source_review?.applying ||
                    status.stage === APPLYING_SOURCES_STAGE,
                )}
                onAccepted={() =>
                  queryClient.invalidateQueries({
                    queryKey: harnessJobKeys.detail(jobId),
                  })
                }
                onCancelled={() => {
                  queryClient.invalidateQueries({
                    queryKey: harnessJobKeys.detail(jobId),
                  });
                  queryClient.invalidateQueries({
                    queryKey: myEnvironmentsListKey(),
                  });
                }}
                onDismiss={() =>
                  navigate(paths.dashboard.simulate.environments.root)
                }
              />
            }
          />
        </Box>
      ) : (
        <Box sx={{ flex: 1, minHeight: 0, overflow: "hidden" }}>
          <ChatSplitPane
            busy={Boolean(chat.running || chat.inFlight || chat.waiting)}
            chat={({ collapse, open, collapseRef }) => (
              <BuilderConsole
                turns={chat.turns}
                running={chat.running}
                onSend={chat.send}
                onStop={chat.stop}
                canStop={chat.inFlight}
                working={chat.working}
                stopping={chat.stopping}
                frozen={chat.frozen}
                frozenReason={chat.frozenReason}
                answerWithOptions={chat.answerWithOptions}
                onCollapse={collapse}
                collapseRef={collapseRef}
                active={open}
              />
            )}
          >
            <Stack
              spacing={2}
              sx={{ p: 2.5, overflowY: "auto", height: "100%" }}
            >
              <Box>
                <Typography sx={{ typography: "m1" }}>
                  The copy&apos;s design
                </Typography>
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  The builder starts from the ready world and adds your change.
                  {!finished &&
                    (approved
                      ? " Approved. The copy is building from this design."
                      : " Nothing is saved until you approve it in the chat.")}
                </Typography>
              </Box>
              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                }}
              >
                <Stack
                  direction="row"
                  justifyContent="space-between"
                  sx={{ px: 1.5, py: 1 }}
                >
                  <Typography sx={{ typography: "m3" }}>Brief</Typography>
                  <Typography
                    sx={{ typography: "s1", color: "text.secondary" }}
                  >
                    What the copy is built from
                  </Typography>
                </Stack>
                <BriefRow label="Description">
                  {customization.change || metadata.design?.requirements}
                </BriefRow>
                <BriefRow label="Sources">
                  {sourceReviewId
                    ? "The ready world, your approved sources and any requested changes"
                    : "The ready world and your change"}
                </BriefRow>
                <BriefRow label="Ready world">{sourceTitle}</BriefRow>
                <BriefRow label="Visibility">
                  Private to your organization. Its scores won&apos;t compare
                  with the ready environment&apos;s.
                </BriefRow>
              </Box>
              {showValidation && (
                <Box
                  sx={{
                    p: 2,
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: 1,
                  }}
                >
                  <Typography sx={{ typography: "m3", mb: 1 }}>
                    {validation.state === "completed"
                      ? "Validation passed"
                      : validation.state === "interrupted"
                        ? "Validation stopped"
                        : validation.state === "failed"
                          ? "Validation needs changes"
                          : validation.phase === "publishing"
                            ? "Finalizing validation"
                            : "Validating your copy"}
                  </Typography>
                  {validation.state === "running" && (
                    <LinearProgress
                      aria-label="Scenario validation"
                      variant={
                        validation.total > 0 ? "determinate" : "indeterminate"
                      }
                      value={
                        validation.total > 0
                          ? (100 * validationCount) / validation.total
                          : undefined
                      }
                    />
                  )}
                  <Typography
                    sx={{ typography: "s1", color: "text.secondary", mt: 1 }}
                  >
                    {validation.state === "completed"
                      ? "The scenario checks passed. The builder is finishing your copy."
                      : validation.state === "interrupted"
                        ? "Validation stopped before the copy was ready."
                        : validation.state === "failed"
                          ? "The builder has the check results and can correct the design."
                          : validation.total > 0
                            ? `${validationCount} of ${validation.total} scenarios checked · ${validation.phase === "postgres" ? "Runtime validation (2 of 2)" : "Initial validation (1 of 2)"}`
                            : "Preparing the environment checks. Larger suites can take several minutes."}
                  </Typography>
                </Box>
              )}
              {state === "completed" && result && (
                <Alert
                  severity="success"
                  action={
                    <Button variant="outlined" size="small" color="inherit" onClick={openCopy}>
                      Use with my agent
                    </Button>
                  }
                >
                  {`Your copy is ready: ${sourceTitle} · copy, ${result.scenario_count} scenarios. It is listed with the ready environments as Private.`}
                </Alert>
              )}
              {(parked || canRecover) && (
                <Alert
                  severity="warning"
                  action={
                    <ViewerLock
                      locked={!canEdit}
                      title={WORKSPACE_COPY.viewer.create}
                    >
                      <Button variant="outlined"
                        size="small"
                        color="inherit"
                        disabled={!canEdit || resume.isPending}
                        onClick={() => resume.mutate()}
                      >
                        Continue
                      </Button>
                    </ViewerLock>
                  }
                >
                  {canRecover
                    ? "The build did not finish. Continue restores your last saved design and reruns validation. Changes made after that save are not included."
                    : "The builder paused on a question nobody answered. Continue picks up where it left off and asks it again."}
                </Alert>
              )}
              {state === "failed" && (
                <Alert severity="error">
                  {status.failure?.message || "The copy couldn't be built."}
                </Alert>
              )}
              {state === "canceled" && (
                <Alert severity="info">
                  This copy was cancelled. The ready environment stays as it
                  was.
                </Alert>
              )}
            </Stack>
          </ChatSplitPane>
        </Box>
      )}
    </Box>
  );
}
CustomizeTheCopy.propTypes = {
  jobId: PropTypes.string.isRequired,
  // The copy's job, as the page polls it.
  job: PropTypes.object,
  // useWorkspaceChat's return: the builder's conversation on this copy.
  chat: PropTypes.object.isRequired,
};
