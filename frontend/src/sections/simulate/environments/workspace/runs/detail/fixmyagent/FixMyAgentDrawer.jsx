import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  CircularProgress,
  Stack,
  Typography,
  Button,
  Tab,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { getApiErrorStatus, getApiErrorText } from "src/utils/apiError";
import SideDrawer from "../../../../components/SideDrawer";
import {
  useDebugAnalysis,
  useRunCalls,
  withCallContext,
} from "src/api/simulate-environments/runDetail";
import DiagnosisPane from "./DiagnosisPane";
import ImaginePane from "./ImaginePane";
import ToolCheckWarningNote from "./ToolCheckWarningNote";
import {
  DEBUG_FAILURES_REFUSALS,
  debugFailuresRefusalReason,
} from "src/api/simulate-environments/debugFailuresRule";

/**
 * Fix my agent — the Debug-failures drawer.
 *
 * Opened by the run header's "Debug failures" button. Opening it requests the
 * run's Omega diagnosis once (`debug-analysis`); the DiagnosisPane shows the
 * issues it found and hands their calls back to the table. A second "Imagine"
 * tab is present but gated (no backend).
 *
 * The drawer uses the shared `SideDrawer`, which already paints the single
 * close-X — so this content deliberately does NOT add its own, or the two would
 * stack in the same corner.
 */
// The API refuses a run with calls that have not finished, or one too small or
// with nothing failed; anything else is a generic failure — raw backend text is
// not user copy.
function refusalMessage(error) {
  return debugFailuresRefusalReason(error?.code);
}

function rerunErrorMessage(error) {
  if (!error) return null;
  const refusal = refusalMessage(error);
  if (refusal) return refusal;
  const statusCode = getApiErrorStatus(error);
  if (statusCode === 402 || statusCode === 403) {
    return (
      getApiErrorText(error, ["message"]) ||
      "Insufficient credits or usage limit reached to re-run analysis."
    );
  }
  return "Couldn't re-run analysis. Try again.";
}

/**
 * @typedef {object} FixMyAgentDrawerProps
 * @property {boolean} [open]
 * @property {() => void} [onClose]
 * @property {string | null} [envId]
 * @property {string} [executionId]
 * @property {boolean} [canRegrade]
 * @property {{ failed?: number | null, failingCalls?: number | null }} [stats]
 * @property {string | null} [blockedReason]
 * @property {boolean} [diagnosisOnly]
 * @property {string | null} [evalsUpdatedAt]
 * @property {() => void} [onLaunch]
 * @property {(callExecutionIds: string[]) => void} [onViewCalls]
 */

/** @param {FixMyAgentDrawerProps} props */
export default function FixMyAgentDrawer({
  open,
  onClose,
  envId,
  executionId,
  canRegrade = false,
  stats,
  blockedReason,
  diagnosisOnly = false,
  evalsUpdatedAt = null,
  onLaunch,
  onViewCalls,
}) {
  const [tab, setTab] = useState("diagnosis");
  const {
    analysis,
    isLoading,
    loadError,
    refetch,
    request,
    rerun,
    resetRequest,
    isRequesting,
    requestError,
  } = useDebugAnalysis(open ? executionId : null, { poll: open });

  // Every open starts from the run as it is now. The drawer stays mounted while
  // closed, so without this a reopen would send no request and keep showing the
  // last refusal. The new request replaces the old error. Declared before the
  // request effect so both run in the same commit, in this order.
  const requested = useRef(null);
  const resetRequestRef = useRef(resetRequest);
  resetRequestRef.current = resetRequest;
  useEffect(() => {
    if (open) {
      requested.current = null;
      resetRequestRef.current?.();
    }
  }, [open, executionId]);

  // An open of an unanalyzed run queues its diagnosis; an analyzed one is read.
  // Never auto-POST when reading the existing diagnosis failed or when the
  // client-side rule blocks a new diagnosis (e.g. unknown call counts).
  useEffect(() => {
    if (
      !open ||
      isLoading ||
      loadError ||
      blockedReason ||
      analysis.status !== "not_requested"
    )
      return;
    if (requested.current === executionId) return;
    requested.current = executionId;
    request();
  }, [
    open,
    isLoading,
    loadError,
    blockedReason,
    analysis.status,
    executionId,
    request,
  ]);

  // One-offs and eval disagreements carry Omega's own prose; their calls give
  // its call ids readable labels.
  const citedIds = useMemo(
    () => [
      ...new Set(
        [...analysis.oneOffs, ...(analysis.evalDisagreements ?? [])].flatMap(
          (way) => way.callIds,
        ),
      ),
    ],
    [analysis.oneOffs, analysis.evalDisagreements],
  );
  const { tasks: citedCalls } = useRunCalls(
    citedIds.length ? executionId : null,
    {
      limit: 500,
      filters: { call_execution_id: citedIds },
    },
  );

  const isReadFailure = Boolean(
    loadError && analysis.status === "not_requested",
  );

  // A refused request (e.g. calls still running) must read as an error, never an
  // endless loader. The rule's refusals hold until the run changes, so they read
  // as a reason with no retry. A retry of a failed diagnosis can fail too: its
  // error replaces the old failure, or Try again would look like it did nothing.
  const view = useMemo(() => {
    const base = isReadFailure
      ? {
          ...analysis,
          status: "failed",
          errorMessage: "Couldn't read this run. Try again.",
          refused: false,
        }
      : blockedReason && analysis.status === "not_requested"
        ? {
            ...analysis,
            status: "failed",
            errorMessage: blockedReason,
            refused: true,
          }
        : requestError &&
            (analysis.status === "not_requested" ||
              analysis.status === "failed")
          ? {
              ...analysis,
              status: "failed",
              errorMessage: refusalMessage(requestError),
              refused: !!DEBUG_FAILURES_REFUSALS[requestError.code],
            }
          : analysis;
    // A failed diagnosis of a run the rule blocks is not read again, so a retry
    // would do nothing: the rule's reason is the next step instead. A failed
    // GET of an existing diagnosis is always retryable.
    const retryBlockedBy =
      base.status === "failed" && !base.refused && !isReadFailure
        ? blockedReason || null
        : null;
    return withCallContext({ ...base, retryBlockedBy }, citedCalls);
  }, [analysis, isReadFailure, requestError, citedCalls, blockedReason]);

  // Once diagnosed, the header counts what the diagnosis counts, so they agree.
  // Before that only the run's failing count shows: it holds errored calls, which
  // the run's measured count leaves out, so the two can read as "19 of 18".
  // Before diagnosis, use the authoritative KPI count. `stats.failed` also
  // includes hosted environment errors and can double-count one failure.
  const failing = view.summary?.brokenCalls ?? stats?.failingCalls ?? 0;
  const countLine = view.summary
    ? `${failing} failing of ${view.summary.measuredCalls} measured`
    : `${failing} failing`;

  // The primary path out of the diagnosis: start a fix from this run. Shown once
  // the diagnosis has finished, to orgs that have Fix my agent switched on.
  // For hosted/non-code agents (Vapi, Retell, endpoint), hide Run Epoch and show
  // the diagnosis-only note instead.
  const { allowed: fixAllowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const canLaunch =
    !diagnosisOnly &&
    fixAllowed &&
    tab === "diagnosis" &&
    view.status === "completed" &&
    view.goals.length + view.oneOffs.length > 0;
  const showScoringWarning =
    tab === "diagnosis" &&
    view.status === "completed" &&
    Boolean(view.scoringWarning);
  const showDiagnosisOnlyNote =
    diagnosisOnly && tab === "diagnosis" && view.status === "completed";
  const isRerunning = Boolean(
    view.hasCompletedReport && (view.isWorking || isRequesting),
  );
  const rerunError =
    view.status === "completed" && requestError
      ? rerunErrorMessage(requestError)
      : null;
  const isStaleAfterEvalChanges = Boolean(
    view.status === "completed" &&
      evalsUpdatedAt &&
      view.recordedAt &&
      Date.parse(evalsUpdatedAt) > Date.parse(view.recordedAt),
  );
  const showRerunAction =
    tab === "diagnosis" && (view.status === "completed" || view.isWorking);

  return (
    <SideDrawer open={open} onClose={onClose} width={{ xs: "100%", sm: 570 }}>
      <Stack sx={{ height: "100%", minHeight: 0 }}>
        {/* Header — the drawer's close-X is the SideDrawer's, not ours. */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{
            px: 2.5,
            py: 2,
            pr: 5,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box
            sx={{
              width: 30,
              height: 30,
              borderRadius: "8px",
              display: "grid",
              placeItems: "center",
              flexShrink: 0,
              color: "status.discovery.fg",
              bgcolor: "status.discovery.bg",
            }}
          >
            <Iconify icon="solar:magic-stick-3-linear" width={14} />
          </Box>
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "m2", fontWeight: 500 }}>
              Debug failures
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {countLine}
            </Typography>
          </Box>
        </Stack>

        {/* Tab bar — Diagnosis (real) and Imagine (gated). */}
        <CustomTabs
          value={tab}
          onChange={(_, v) => setTab(v)}
          sx={{
            boxShadow: "none",
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Tab
            value="diagnosis"
            label="Diagnosis"
            icon={<Iconify icon="solar:document-medicine-linear" width={13} />}
            iconPosition="start"
          />
          <Tab
            value="imagine"
            label="Imagine"
            icon={<Iconify icon="solar:magic-stick-3-linear" width={13} />}
            iconPosition="start"
          />
        </CustomTabs>

        {showRerunAction && (
          <Stack
            spacing={0.75}
            sx={{
              px: 2.5,
              py: 1.25,
              borderBottom: "1px solid",
              borderColor: "divider",
              bgcolor: isStaleAfterEvalChanges
                ? "status.warning.bg"
                : "background.paper",
              flexShrink: 0,
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              spacing={1.25}
            >
              <Stack direction="row" alignItems="center" spacing={0.75}>
                {isRerunning ? (
                  <CircularProgress size={13} thickness={5} />
                ) : isStaleAfterEvalChanges ? (
                  <Iconify
                    icon="solar:danger-triangle-linear"
                    width={15}
                    sx={{ color: "status.warning.fg", flexShrink: 0 }}
                  />
                ) : null}
                <Typography
                  sx={{
                    typography: "s3",
                    color: isStaleAfterEvalChanges
                      ? "status.warning.fg"
                      : "text.secondary",
                  }}
                >
                  {isRerunning
                    ? "Re-running diagnosis…"
                    : isStaleAfterEvalChanges
                      ? "Evals changed since this diagnosis ran."
                      : "Using current run eval verdicts."}
                </Typography>
              </Stack>
              <Button
                variant="outlined"
                size="small"
                disabled={
                  view.isWorking || isRequesting || Boolean(blockedReason)
                }
                onClick={rerun}
              >
                Re-run analysis
              </Button>
            </Stack>
            {rerunError && (
              <Typography
                role="alert"
                sx={{ typography: "s3", color: "error.main" }}
              >
                {rerunError}
              </Typography>
            )}
          </Stack>
        )}

        {tab === "diagnosis" ? (
          <DiagnosisPane
            analysis={view}
            isLoading={isLoading}
            isRequesting={isRequesting}
            onRetry={() => (isReadFailure ? refetch() : request())}
            onViewCalls={onViewCalls}
          />
        ) : (
          <ImaginePane />
        )}

        {(showScoringWarning || canLaunch || showDiagnosisOnlyNote) && (
          <Stack
            spacing={1.25}
            sx={{
              px: 2.5,
              py: 2,
              borderTop: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            {showScoringWarning && (
              <ToolCheckWarningNote
                envId={envId}
                executionId={executionId}
                warning={view.scoringWarning}
                canRegrade={canRegrade}
                onViewCalls={onViewCalls}
                onRegraded={onClose}
              />
            )}
            {showDiagnosisOnlyNote ? (
              <Stack
                direction="row"
                alignItems="center"
                spacing={1}
                data-testid="diagnosis-only-note"
              >
                <Iconify
                  icon="solar:info-circle-linear"
                  width={14}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  Diagnosis only — this agent runs outside Future AGI. Apply
                  changes where it is hosted.
                </Typography>
              </Stack>
            ) : canLaunch ? (
              /* Fix my agent: opens the launch form for this run. */
              <Button
                fullWidth
                variant="contained"
                color="primary"
                onClick={onLaunch}
                startIcon={
                  <Iconify icon="solar:magic-stick-3-bold" width={14} />
                }
              >
                Run Epoch
              </Button>
            ) : null}
          </Stack>
        )}
      </Stack>
    </SideDrawer>
  );
}

FixMyAgentDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  envId: PropTypes.string,
  executionId: PropTypes.string,
  canRegrade: PropTypes.bool,
  stats: PropTypes.shape({
    failed: PropTypes.number,
    failingCalls: PropTypes.number,
  }),
  // Why the rule blocks a new diagnosis of this run, or null.
  blockedReason: PropTypes.string,
  // Hosted/non-code agents (Vapi, Retell, endpoint) show diagnosis only, never Run Epoch.
  diagnosisOnly: PropTypes.bool,
  evalsUpdatedAt: PropTypes.string,
  onLaunch: PropTypes.func,
  onViewCalls: PropTypes.func,
};
