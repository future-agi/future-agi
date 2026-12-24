import PropTypes from "prop-types";
import { useState } from "react";
import { useLocation } from "react-router-dom";
import { Box, Button, Link, Stack, Tab, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { CustomTabs } from "src/components/tabs/tabs";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  INTERNAL_CONFIG_FAILURE_CODES,
  OUR_FAILURES,
} from "src/api/simulate-environments/fixRuns";
import { useFixRunSandboxLogs } from "src/api/simulate-environments/sandboxLogs";
import { LogViewer } from "src/sections/simulate/components/logs";
import {
  isOutsideAttempt,
  useCodingAgentAttemptsEnabled,
  usedTheRunsLastAttempt,
} from "src/api/simulate-environments/codingAgent";
import { isVerifyChange } from "src/api/simulate-environments/verifyChange";

import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

import CandidatesTable from "./CandidatesTable";
import CopyForCodingAgentButton from "./CopyForCodingAgentButton";
import EpochEnding from "./EpochEnding";
import FinishedDiagnosis from "./FinishedDiagnosis";
import FixVerdict from "./FixVerdict";
import FixDecisionDrawer from "./FixDecisionDrawer";
import KeepAsMustPassBar from "./KeepAsMustPassBar";
import LaunchFixDialog from "./LaunchFixDialog";
import ExtendEpochBar from "./ExtendEpochBar";
import RetryButton from "./RetryButton";
import ShipButton from "./ShipButton";
import StaleRecheckBanner from "./StaleRecheckBanner";
import TrialChart from "./TrialChart";
import VerifyChangeDrawer from "./VerifyChangeDrawer";
import {
  candidateNumber,
  endingBroke,
  checkRunHref,
  endingLabel,
  endingSentence,
  endingSpent,
  headline,
  isReadyToShip,
  isStaleForShip,
  noSafeNumbers,
  ranVariations,
  winnerOf,
} from "./fixRunView";

// The header actions of a finished fix: how it was decided, the winner's
// changes, and Ship. A failed fix's Retry is its ending's one way on.
export function FinishedActions({ fix, onReview }) {
  const [deciding, setDeciding] = useState(false);
  const winner = winnerOf(fix);
  const ready = isReadyToShip(fix);
  return (
    <>
      {(fix.candidates || []).length > 0 && (
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:shield-check-linear" width={14} />}
          onClick={() => setDeciding(true)}
        >
          How it was decided
        </Button>
      )}
      {ready && (
        <Button
          size="small"
          variant="outlined"
          endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
          onClick={() => onReview(winner.id)}
        >
          {`Review Candidate ${candidateNumber(winner, fix.candidates)}`}
        </Button>
      )}
      <ShipButton fix={fix} />
      <FixDecisionDrawer
        fix={fix}
        open={deciding}
        onClose={() => setDeciding(false)}
      />
    </>
  );
}
FinishedActions.propTypes = {
  fix: PropTypes.object.isRequired,
  onReview: PropTypes.func.isRequired,
};

// The run page's tab strip (RunDetail), so a fix's tabs read the same. It stays
// pinned while a long tab scrolls, so the open tab is always in view.
const TABS_SX = {
  borderBottom: "1px solid",
  borderColor: "divider",
  mb: 1.5,
  position: "sticky",
  top: 0,
  zIndex: 2,
  bgcolor: "background.paper",
};

const TABS = [
  { id: "trials", label: "Candidates" },
  { id: "changes", label: "Changes" },
  { id: "scenarios", label: "Scenarios" },
  { id: "cost", label: "Cost" },
  { id: "logs", label: "Logs" },
];

// What the no-safe headline rests on, behind a toggle: each trial's rejecting check in
// plain words.
function NoSafeNumbers({ fix }) {
  const [open, setOpen] = useState(false);
  const { trials } = noSafeNumbers(fix);
  if (!trials.length) return null;
  const line = { typography: "s3", color: "text.secondary" };
  return (
    <Box sx={{ mb: 1 }}>
      <Button size="small" onClick={() => setOpen((o) => !o)} sx={{ px: 0 }}>
        {open ? "Hide each candidate's result" : "Show each candidate's result"}
      </Button>
      {open && (
        <Stack spacing={0.5} sx={{ mt: 0.5 }} data-testid="no-safe-numbers">
          {trials.map((t) => (
            <Typography key={t.attempt} sx={line}>
              {`Candidate ${t.attempt} · ${t.label}: ${t.detail}`}
            </Typography>
          ))}
        </Stack>
      )}
    </Box>
  );
}
NoSafeNumbers.propTypes = { fix: PropTypes.object.isRequired };

// What is left to do when a fix found no safe improvement: keep the current
// version, read the evidence, or start a new fix on other cases or parts of the
// agent. Each is an action the product already has.
function WhatToTryNext({ fix, onTab, onLaunch }) {
  const [deciding, setDeciding] = useState(false);
  const { canRun } = useSimulationAccess();
  const tried = (fix.candidates || []).length > 0;
  const line = { typography: "s1", color: "text.secondary" };
  return (
    <Box data-testid="what-to-try-next">
      <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.5 }}>
        What to try next
      </Typography>
      <Stack spacing={0.5}>
        <Typography sx={line}>
          Keep the current version. This epoch changed nothing: your agent
          changes only when you ship a candidate.
        </Typography>
        {tried && (
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography sx={line}>
              Read why each candidate was rejected.
            </Typography>
            <Button variant="outlined" size="small" onClick={() => onTab?.("trials")}>
              See the candidates
            </Button>
            <Button variant="outlined" size="small" onClick={() => setDeciding(true)}>
              How it was decided
            </Button>
          </Stack>
        )}
        {fix.source_run_id && (
          <Stack direction="row" alignItems="center" spacing={1}>
            <Typography sx={line}>
              Pick other failing cases, or let an epoch change other parts of
              the agent.
            </Typography>
            <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
              <Button variant="outlined" size="small" disabled={!canRun} onClick={onLaunch}>
                Run a new epoch
              </Button>
            </ViewerLock>
          </Stack>
        )}
      </Stack>
      {tried && (
        <FixDecisionDrawer
          fix={fix}
          open={deciding}
          onClose={() => setDeciding(false)}
        />
      )}
    </Box>
  );
}
WhatToTryNext.propTypes = {
  fix: PropTypes.object.isRequired,
  onTab: PropTypes.func,
  onLaunch: PropTypes.func.isRequired,
};

// An ending's one way on: retry a failed epoch the platform lets you retry,
// else run a new one where Run Epoch lives, on the issue it came from or the
// run it started from. With neither left, the sentence says what to do. A
// no-safe ending offers only the issue's: its run's is in What to try next.
// A viewer sees each one locked, with why.
// An attempt from a person's own coding agent goes on in that agent: its one way on
// is the brief to paste there, never a retry or Run Epoch. After the run's last
// counted attempt, or while coding-agent attempts are disabled, return null so
// EpochEnding renders no empty action container.
function endingPrimary(fix, onLaunch, onVerify, canRun, codingAgentEnabled) {
  if (isVerifyChange(fix)) {
    return (
      <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canRun}
          startIcon={<Iconify icon="solar:check-circle-linear" width={14} />}
          onClick={onVerify}
        >
          Verify another version
        </Button>
      </ViewerLock>
    );
  }
  if (isOutsideAttempt(fix)) {
    if (
      !codingAgentEnabled ||
      !fix.source_run_id ||
      usedTheRunsLastAttempt(
        fix.request?.outside_candidate?.number,
        fix.counted,
      )
    ) {
      return null;
    }
    return (
      <CopyForCodingAgentButton
        sourceRunId={fix.source_run_id}
        variant="contained"
        data-testid="attempt-copy-for-coding-agent"
      />
    );
  }
  // Retry lives here, never in the header: the ending's one primary.
  if (fix.state === "failed" && fix.retryable) return <RetryButton fix={fix} />;
  // Extending budget or time to continue lives in ExtendEpochBar.
  if (
    (fix.state === "out_of_budget" || fix.state === "out_of_time") &&
    fix.continuable
  ) {
    return null;
  }
  const again = {
    size: "small",
    variant: "contained",
    color: "primary",
    disabled: !canRun,
    startIcon: <Iconify icon="solar:play-linear" width={14} />,
  };
  let button = null;
  if (fix.issue) {
    button = (
      <Button variant="outlined"
        {...again}
        component={RouterLink}
        href={paths.dashboard.errorFeed.detail(fix.issue.cluster_id)}
      >
        Run Epoch again
      </Button>
    );
  } else if (fix.source_run_id && fix.state !== "no_improvement") {
    button = (
      <Button variant="outlined" {...again} onClick={onLaunch}>
        Run Epoch again
      </Button>
    );
  }
  if (!button) return null;
  return (
    <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
      {button}
    </ViewerLock>
  );
}

function variationEvidence(fix, backTo) {
  if (fix.state !== "too_few_cases") return null;
  const showGuidance = ranVariations(fix) && Boolean(fix.failure?.message);
  const kept = Object.entries(fix.request?.variation_parents || {});
  const names = fix.scenario_names;
  const href = checkRunHref(fix, "variations");
  if (!showGuidance && !kept.length && !href) return null;
  return (
    <>
      {showGuidance && (
        <Typography
          sx={{
            typography: "s1",
            color: "text.secondary",
            mb: kept.length || href ? 1 : 0,
          }}
          data-testid="too-few-variations-guidance"
        >
          Add more failing scenarios to the environment or run again.
        </Typography>
      )}
      {kept.length > 0 && (
        <>
          <Typography component="h3" sx={{ typography: "s1", fontWeight: 500 }}>
            Kept variations
          </Typography>
          <Box
            component="ul"
            sx={{
              my: 0.5,
              pl: 2.5,
              typography: "s1",
              overflowWrap: "anywhere",
            }}
          >
            {kept.map(([variation, parent]) => (
              <li key={variation}>
                {`${names?.[variation] || "Unnamed variation"} — variation of ${names?.[parent] || "Unnamed scenario"}`}
              </li>
            ))}
          </Box>
        </>
      )}
      {href && (
        <Link
          component={RouterLink}
          href={href}
          state={{ backTo }}
          sx={{ typography: "s1" }}
        >
          Open variations run
        </Link>
      )}
    </>
  );
}

// Screen 3: a finished fix. A ready fix leads with its verdict; any other
// ending reads in the one ending layout, says why it ended, and ships nothing.
export default function FixFinishedView({
  fix,
  tab,
  onTab,
  renderTab,
  fixLog = null,
  onOpenLogs,
}) {
  const location = useLocation();
  const [launching, setLaunching] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const { canRun } = useSimulationAccess();
  const codingAgentEnabled = useCodingAgentAttemptsEnabled();
  const verify = isVerifyChange(fix);
  const ready = isReadyToShip(fix);
  const trials = fix.candidates || [];
  // An attempt's or verify run's no-safe ending names its next step itself: it
  // has no engine search to show numbers for, or other cases to try.
  const noSafe =
    fix.state === "no_improvement" && !isOutsideAttempt(fix) && !verify;
  const ending = !ready && headline(fix);
  const hasDiagnosis = Boolean(
    fix.diagnosis &&
      ((fix.diagnosis.causes?.length ?? 0) > 0 || fix.state !== "failed"),
  );
  const infraEnded =
    fix.state === "failed" &&
    (!fix.failure?.code || OUR_FAILURES.has(fix.failure.code));
  // Suppress the inline log excerpt for operator/config failure codes so raw
  // internal error strings (e.g. missing operator env vars) are not echoed
  // under the headline; pre-existing OUR_FAILURES (e.g. fix_engine_died) keep
  // their inline excerpt and operators can still inspect the Logs tab.
  const showInlineLogExcerpt =
    infraEnded &&
    !(fix.failure?.code && INTERNAL_CONFIG_FAILURE_CODES.has(fix.failure.code));
  const tabs = verify
    ? TABS.filter((t) => t.id !== "changes")
    : ready
      ? TABS
      : TABS.filter(
          (t) => t.id === "trials" || t.id === "cost" || t.id === "logs",
        );
  const current = tabs.find((t) => t.id === tab) ? tab : "trials";
  const fixLogQuery = useFixRunSandboxLogs(fix?.id, {
    enabled: Boolean(
      fix?.id && (current === "logs" || (showInlineLogExcerpt && !fixLog)),
    ),
    live: false,
  });
  const resolvedLog = fixLogQuery.data ?? fixLog ?? null;
  // The server's sentences, as the pull request says them.
  const flaky = fix.flaky_protected_text || [];
  const launch = () => setLaunching(true);
  const openVerify = () => setVerifying(true);
  return (
    <Box data-testid="fix-finished-view" sx={{ px: 3, py: 2.5 }}>
      {isStaleForShip(fix) && <StaleRecheckBanner fix={fix} />}
      {ready && <FixVerdict fix={fix} />}
      {ready && <KeepAsMustPassBar fix={fix} />}
      {(fix.state === "out_of_budget" || fix.state === "out_of_time") &&
        fix.continuable && <ExtendEpochBar fix={fix} />}
      {ending && (
        <EpochEnding
          label={endingLabel(fix)}
          danger={endingBroke(fix)}
          sentence={endingSentence(fix)}
          spent={endingSpent(fix)}
          primary={endingPrimary(
            fix,
            launch,
            openVerify,
            canRun,
            codingAgentEnabled,
          )}
          fixLog={showInlineLogExcerpt ? resolvedLog : null}
          onOpenLogs={onOpenLogs ?? (() => onTab?.("logs"))}
          diagnosis={
            hasDiagnosis ? <FinishedDiagnosis fix={fix} embedded /> : null
          }
        >
          {noSafe ? (
            <>
              <NoSafeNumbers fix={fix} />
              <WhatToTryNext fix={fix} onTab={onTab} onLaunch={launch} />
            </>
          ) : (
            variationEvidence(fix, location.pathname)
          )}
        </EpochEnding>
      )}
      {!ending && <FinishedDiagnosis fix={fix} />}
      {flaky.length > 0 && (
        <Box data-testid="flaky-protected" sx={{ mb: 2 }}>
          {flaky.map((line) => (
            <Typography
              key={line}
              sx={{ typography: "s1", color: "text.secondary" }}
            >
              {line}
            </Typography>
          ))}
        </Box>
      )}
      <CustomTabs value={current} onChange={(_, v) => onTab(v)} sx={TABS_SX}>
        {tabs.map((t) => (
          <Tab
            key={t.id}
            value={t.id}
            label={
              t.id === "trials" ? `${t.label} (${trials.length})` : t.label
            }
          />
        ))}
      </CustomTabs>
      {current === "trials" ? (
        trials.length > 0 ? (
          <>
            {/* Another epoch starts from its own folds, never this one's. */}
            <CandidatesTable key={fix.id} fix={fix} />
            {/* Every candidate's target pass rate, until the design's
                All measurements view replaces it. */}
            <Box sx={{ mt: 2 }}>
              <TrialChart candidates={trials} finished />
            </Box>
          </>
        ) : (
          <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
            No candidates ran.
          </Typography>
        )
      ) : current === "logs" ? (
        <LogViewer
          log={resolvedLog}
          loading={!resolvedLog && fixLogQuery.isLoading}
          error={fixLogQuery.error ?? null}
          onRetry={fixLogQuery.refetch}
          retrying={Boolean(fixLogQuery.isFetching)}
          emptyText="No sandbox log for this Epoch yet."
          onDownload={resolvedLog ? fixLogQuery?.download : undefined}
          onLoadMore={fixLogQuery?.hasMore ? fixLogQuery.loadMore : undefined}
          loadingMore={Boolean(fixLogQuery?.loadingMore)}
        />
      ) : (
        renderTab?.(current)
      )}
      {/* Kept mounted and toggled, as on the run page, so the drawer slides
          in and out (MUI skips the transition for a drawer mounted open). */}
      {ending && !verify && fix.source_run_id && (
        <LaunchFixDialog
          open={launching}
          envId={fix.environment_id}
          sourceRunId={fix.source_run_id}
          onClose={() => setLaunching(false)}
        />
      )}
      {verify && (
        <VerifyChangeDrawer
          open={verifying}
          envId={fix.environment_id}
          initialRunId={fix.source_run_id}
          onClose={() => setVerifying(false)}
        />
      )}
    </Box>
  );
}

FixFinishedView.propTypes = {
  fix: PropTypes.object.isRequired,
  tab: PropTypes.string,
  onTab: PropTypes.func,
  renderTab: PropTypes.func,
  fixLog: PropTypes.object,
  onOpenLogs: PropTypes.func,
};
