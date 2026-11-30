import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Collapse, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import CustomTooltip from "src/components/tooltip";
import { useRecheck } from "src/api/simulate-environments/readiness";
import {
  isVersioningDisabled,
  useRetryAgentVersion,
} from "src/api/simulate-environments/versions";
import { runStatusOf } from "src/utils/runStatus";
import { refusalText } from "../../evals/refusalText";
import CredentialsForm from "../../agents/CredentialsForm";
import { checkMissing } from "../../agents/agentVersionStatus";
import PlanRow, { PlanRowSkeleton } from "../PlanRow";
import FixGroups from "./FixGroups";
import ReadinessLine from "./ReadinessLine";
import SavedCredentials from "./SavedCredentials";
import Spinner from "./Spinner";
import useMissingCredentials from "./useMissingCredentials";
import { boxSx, lineSx } from "./readinessStyles";
import { READY_TO_RUN_COPY as COPY } from "./readiness.constants";

// The check state's dot: info while it waits or runs, danger when it holds the run, warning when it couldn't settle.
const STATE_ROLE = {
  checking: "info",
  unchecked: "info",
  failed: "danger",
  refused: "danger",
  ours: "warning",
  retry: "warning",
  unavailable: "warning",
  alreadyChecked: "info",
};

function stateText(state, reason) {
  const text = COPY.states[state];
  return typeof text === "function" ? text(reason) : text;
}

const areaLabel = (area) => COPY.areas[area] || area;

/**
 * Whether the picked agent, environment and scenario versions can run together: what isn't ready and why, its
 * fix, and a Re-check of the pair. The dialog owns the report; this says when a re-check is being sent.
 */
export default function ReadyToRunSection({
  envId,
  picks,
  keys = null,
  trials = 1,
  readiness,
  view,
  onSendingChange,
  onOpenAgentVersions,
  onGoToChat,
  stale = false,
  nothingPicked = false,
}) {
  const recheck = useRecheck(envId);
  const retryAgent = useRetryAgentVersion(envId);
  // Which line's button started the check, so that button shows it running.
  const [pressed, setPressed] = useState(null);
  // One line open at a time keeps the section short; the dialog body scrolls.
  const [openArea, setOpenArea] = useState(null);
  // After an agent retry, until the report has been read again.
  const [refreshing, setRefreshing] = useState(false);
  const picksKey = JSON.stringify(picks || {});
  const agentId = readiness.data?.pairing?.agent_version?.id;
  const missing = useMissingCredentials(
    envId,
    agentId,
    picksKey,
    Boolean(view?.groups),
  );
  const sending =
    recheck.isPending || retryAgent.isPending || refreshing || missing.checking;
  useEffect(() => {
    onSendingChange?.(sending);
  }, [sending, onSendingChange]);
  useEffect(() => () => onSendingChange?.(false), [onSendingChange]);
  // Other picks start with nothing open, nothing running and no answer from the last picks' re-check.
  const { reset: resetRecheck } = recheck;
  const { reset: resetRetry } = retryAgent;
  useEffect(() => {
    setPressed(null);
    setOpenArea(null);
    resetRecheck();
    resetRetry();
  }, [picksKey, resetRecheck, resetRetry]);

  // The Readiness row alone, for the states with no report to show.
  const onlyRow = (value, action = null) => (
    <Box
      data-testid="ready-to-run"
      sx={{ borderTop: "1px solid", borderColor: "divider" }}
    >
      <PlanRow label={COPY.rowLabel} action={action}>
        {value}
      </PlanRow>
    </Box>
  );
  // Readiness is asked about picked scenarios only, so a kept answer about earlier picks doesn't apply.
  if (nothingPicked) {
    return onlyRow(
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {COPY.summary.nothingPicked}
      </Typography>,
    );
  }
  if (!view) {
    // No saved version yet: nothing to check, and the run still goes.
    if (isVersioningDisabled(readiness.error)) {
      return onlyRow(
        <CustomTooltip show size="small" arrow title={COPY.noVersions}>
          <Typography
            data-testid="ready-to-run-no-versions"
            sx={{ typography: "s1", color: "text.secondary" }}
          >
            {COPY.summary.noVersions}
          </Typography>
        </CustomTooltip>,
      );
    }
    if (readiness.isError) {
      return onlyRow(
        <CustomTooltip show size="small" arrow title={COPY.loadError}>
          <Box component="span" sx={{ display: "inline-flex" }}>
            <StatusBadge
              status="failed"
              role="danger"
              label={COPY.summary.loadError}
              variant="dot"
            />
          </Box>
        </CustomTooltip>,
        <Button
          size="small"
          color="inherit"
          onClick={() => readiness.refetch()}
          sx={{ color: "text.secondary", py: 0 }}
        >
          {COPY.tryAgain}
        </Button>,
      );
    }
    // Loading, or waiting on what it is asked about (the suite's scenarios).
    return (
      <Box
        data-testid="ready-to-run"
        role="progressbar"
        aria-busy="true"
        aria-label={COPY.title}
        sx={{ borderTop: "1px solid", borderColor: "divider" }}
      >
        <PlanRowSkeleton label={COPY.rowLabel} width={96} />
      </Box>
    );
  }

  // A re-check reads as running from the click, not from the next report.
  const checking = view.state === "checking" || sending;
  const dimSx = { ...lineSx, opacity: checking ? 0.5 : 1 };
  const runRecheck = (from = null) => {
    setPressed(from);
    retryAgent.reset();
    recheck.mutate(picks);
  };
  const runRetryAgent = (from = null) => {
    setPressed(from);
    recheck.reset();
    setRefreshing(true);
    retryAgent.mutate(
      { versionId: agentId },
      {
        onSettled: async () => {
          try {
            await readiness.refetch();
          } finally {
            setRefreshing(false);
          }
        },
      },
    );
  };
  const blockers = view.open.filter((line) => line.status === "blocked").length;
  const readyLabels = view.ready.map(areaLabel);
  // Grading is ready only once some scenario is known to be gradable.
  if (view.grading.gradable > 0 && !view.grading.notGradable) {
    readyLabels.push(COPY.areas.grading);
  }
  // A re-check or retry the server turned down says so, in its words.
  const refusal = recheck.isError ? recheck.error : retryAgent.error;
  const answer = recheck.data?.validation;
  const cantCheck = answer?.state === "unavailable";
  // A pair already certified starts no check: ready, with no job.
  const alreadyChecked = answer?.state === "ready" && !answer.job_id;
  let noteState = view.state;
  if (checking) noteState = "checking";
  else if (refusal) noteState = "refused";
  else if (cantCheck) noteState = "unavailable";
  else if (alreadyChecked) noteState = "alreadyChecked";
  const note = stateText(
    noteState,
    refusal ? refusalText(refusal, "") : view.stateReason,
  );

  const renderLine = (line, chatFix = null) => {
    const asksValues = Boolean(view.groups) && line.fix?.type === "preflight";
    const toggle = () =>
      setOpenArea((area) => (area === line.area ? null : line.area));
    return (
      <ReadinessLine
        key={line.area}
        line={line}
        envId={envId}
        picks={picks}
        keys={keys}
        trials={trials}
        report={view.computedAt}
        open={openArea === line.area}
        onToggle={toggle}
        checking={checking}
        inFlight={checking && pressed === line.area}
        onRecheck={() => runRecheck(line.area)}
        onRetryAgent={() => runRetryAgent(line.area)}
        onOpenAgentVersions={onOpenAgentVersions}
        chatFix={chatFix}
        saved={
          asksValues && missing.saved ? (
            <SavedCredentials version={missing.saved} />
          ) : null
        }
        credentials={
          asksValues && missing.asked ? (
            <CredentialsForm
              // Its rows are seeded once: a new version or new missing names starts it again.
              key={`${missing.asked.id}:${checkMissing(missing.asked).join(",")}`}
              envId={envId}
              version={missing.asked}
              onSaved={(data) => {
                setPressed(line.area);
                missing.onSaved(data);
              }}
              onCancel={toggle}
              extras={false}
              saveLabel={COPY.saveAndRecheck}
              note={COPY.credentialsNote}
            />
          ) : null
        }
      />
    );
  };

  const hasGroupLines = Object.values(view.groups || {}).some(
    (lines) => lines.length > 0,
  );
  // The card shows only while there is something to do or the check has something to say.
  const showCard =
    checking || Boolean(note) || view.open.length > 0 || hasGroupLines;
  const limitCount =
    view.limits.length + (view.grading.notGradable > 0 ? 1 : 0);
  let summary = COPY.summary.ready;
  let summaryRole = "success";
  if (checking) {
    summary = COPY.summary.checking;
    summaryRole = "info";
  } else if (blockers) {
    summary = COPY.summary.blockers(blockers);
    summaryRole = "danger";
  } else if (note && COPY.summary[noteState]) {
    summary = COPY.summary[noteState];
    summaryRole = STATE_ROLE[noteState];
  } else if (view.open.length) {
    summary = COPY.summary.toLook(view.open.length);
    summaryRole = "warning";
  }
  const allReady = view.open.length === 0 && view.limits.length === 0;

  return (
    <Box
      data-testid="ready-to-run"
      aria-busy={stale}
      sx={{
        borderTop: "1px solid",
        borderColor: "divider",
        opacity: stale ? 0.5 : 1,
        transition: "opacity 150ms",
      }}
    >
      <PlanRow
        label={COPY.rowLabel}
        action={
          showCard ? null : (
            <Button
              size="small"
              color="inherit"
              onClick={() => runRecheck()}
              sx={{ color: "text.secondary", py: 0 }}
            >
              {COPY.recheck}
            </Button>
          )
        }
      >
        <CustomTooltip
          show={!showCard && readyLabels.length > 0}
          size="small"
          arrow
          title={COPY.moreReady(readyLabels, allReady)}
        >
          <Box
            component="span"
            data-testid="readiness-summary"
            sx={{ display: "inline-flex" }}
          >
            <StatusBadge
              status={noteState}
              role={summaryRole}
              label={summary}
              variant="dot"
            />
          </Box>
        </CustomTooltip>
      </PlanRow>
      <Collapse in={showCard} unmountOnExit>
        <Box sx={{ ...boxSx, mb: 1 }}>{card()}</Box>
      </Collapse>
      {limitCount > 0 && (
        <KnownLimits count={limitCount}>{limitRows()}</KnownLimits>
      )}
    </Box>
  );

  function limitRows() {
    return (
      <>
        {view.limits.map((line) => (
          <Stack
            key={line.area}
            direction="row"
            spacing={1}
            alignItems="center"
            sx={dimSx}
          >
            <StatusBadge
              status={line.status}
              // The status in words too, never the dot's colour alone.
              label={`${areaLabel(line.area)}: ${runStatusOf(line.status).label}`}
              variant="dot"
            />
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
            >
              {line.reason}
            </Typography>
          </Stack>
        ))}
        {view.grading.notGradable > 0 && (
          <Stack direction="row" spacing={1} alignItems="center" sx={dimSx}>
            <StatusBadge
              status="partial"
              label={COPY.areas.grading}
              variant="dot"
            />
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.notGradable(view.grading.notGradable)}
            </Typography>
          </Stack>
        )}
      </>
    );
  }

  function card() {
    return (
      <>
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ px: 1.5, py: 1 }}
        >
          <Typography noWrap sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
            <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
              {COPY.title}
            </Box>
            <Box component="span" sx={{ color: "text.secondary" }}>
              {` · ${checking ? COPY.checkingPair : COPY.blockers(blockers)}`}
            </Box>
          </Typography>
          <Button
            size="small"
            variant="outlined"
            disabled={checking}
            startIcon={checking ? <Spinner /> : null}
            onClick={() => runRecheck()}
            sx={{ py: 0, flexShrink: 0 }}
          >
            {checking ? COPY.checking : COPY.recheck}
          </Button>
        </Stack>
        {note && (
          <Stack direction="row" spacing={0.75} alignItems="center" sx={lineSx}>
            <StatusBadge
              status={noteState}
              role={STATE_ROLE[noteState]}
              label=""
              variant="dot"
              sx={{ gap: 0 }}
            />
            <Typography
              aria-live="polite"
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              {note}
            </Typography>
          </Stack>
        )}
        {view.groups ? (
          <FixGroups
            envId={envId}
            picks={picks}
            groups={view.groups}
            checking={checking}
            renderLine={renderLine}
            onRecheck={() => runRecheck()}
            onGoToChat={onGoToChat}
          />
        ) : (
          view.open.map((line) => renderLine(line))
        )}
        {readyLabels.length > 0 && (
          <Stack
            direction="row"
            spacing={0.75}
            alignItems="flex-start"
            sx={dimSx}
          >
            {/* As tall as one text line, so the dot sits on the first. */}
            <StatusBadge
              status="supported"
              label=""
              variant="dot"
              sx={{ gap: 0, height: 16 }}
            />
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", minWidth: 0 }}
            >
              {COPY.moreReady(readyLabels, allReady)}
            </Typography>
          </Stack>
        )}
      </>
    );
  }
}

/** The stated limits, folded under one line: they never hold a run. */
function KnownLimits({ count, children }) {
  const [open, setOpen] = useState(false);
  return (
    <Box sx={{ pb: 1 }}>
      <Stack
        direction="row"
        spacing={0.5}
        alignItems="center"
        sx={{ py: 0.25 }}
      >
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {COPY.knownLimits(count)}
        </Typography>
        <Button
          size="small"
          color="inherit"
          aria-expanded={open}
          onClick={() => setOpen((was) => !was)}
          endIcon={
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={12}
              sx={{
                transform: open ? "rotate(180deg)" : "none",
                transition: (theme) => theme.transitions.create("transform"),
              }}
            />
          }
          sx={{
            typography: "s3",
            color: "text.secondary",
            py: 0,
            px: 0.5,
            minWidth: 0,
            "& .MuiButton-endIcon": { ml: 0.25 },
          }}
        >
          {open ? COPY.hideLimits : COPY.showLimits}
        </Button>
      </Stack>
      <Collapse in={open} unmountOnExit>
        <Box
          data-testid="known-limits"
          sx={{ ...boxSx, "& > :first-of-type": { borderTop: 0 } }}
        >
          {children}
        </Box>
      </Collapse>
    </Box>
  );
}

KnownLimits.propTypes = {
  count: PropTypes.number.isRequired,
  children: PropTypes.node,
};

ReadyToRunSection.propTypes = {
  envId: PropTypes.string,
  picks: PropTypes.object,
  keys: PropTypes.arrayOf(PropTypes.string),
  // Repeats per scenario; more than one needs World resets.
  trials: PropTypes.number,
  // The readiness query for these picks and scenarios.
  readiness: PropTypes.shape({
    data: PropTypes.object,
    error: PropTypes.any,
    isLoading: PropTypes.bool,
    isError: PropTypes.bool,
    refetch: PropTypes.func,
  }).isRequired,
  // readinessView of the report, or null before it lands.
  view: PropTypes.object,
  // Told while a re-check or agent retry is being sent, so Run waits for it.
  onSendingChange: PropTypes.func,
  onOpenAgentVersions: PropTypes.func,
  // Set where the page has no builder chat to follow a fix in.
  onGoToChat: PropTypes.func,
  // The report is the last pick's while a changed pick of scenarios is read: shown dimmed.
  stale: PropTypes.bool,
  // No scenario is picked, so there is nothing to ask readiness about.
  nothingPicked: PropTypes.bool,
};
