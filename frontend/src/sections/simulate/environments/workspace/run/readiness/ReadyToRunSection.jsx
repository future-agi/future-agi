import { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Collapse, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import StatusBadge from "src/components/status-badge/StatusBadge";
import CustomTooltip from "src/components/tooltip";
import Iconify from "src/components/iconify";
import { useRecheck } from "src/api/simulate-environments/readiness";
import {
  isReadinessNotApplicable,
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
import {
  BLOCKER_TO_CHECK_ID,
  READINESS_LINE_STATUS,
  dedupeReadinessLines,
  formatReadinessCheckLabel,
} from "../liveRunPlan.constants";
import {
  RunPlanBlockersList,
  RunPlanReadinessRows,
} from "../RunPlanChecksSection";
import { boxSx, lineSx } from "./readinessStyles";
import { asLine } from "./readinessView";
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
const isBlocked = (line) => line.status === "blocked";

/**
 * The Readiness row's verdict: how many of the picked scenarios will run, or why none can start, with what's left
 * to know after it. Without the report's count it falls back to the check's own state.
 */
function verdictOf({ selection, checking, blockers, view, noteState, isBenchmark = false }) {
  const { running, requested, next } = selection || {};
  const counted = Number.isInteger(running) && requested > 0;
  if (checking) return { title: COPY.summary.checking, role: "info" };
  if (noteState === "failed")
    return {
      title: COPY.summary.cantStart,
      rest: COPY.verdictRest.failed,
      role: "danger",
    };
  if (noteState === "refused")
    return { title: COPY.summary.refused, role: "danger" };
  if (!counted) {
    if (blockers)
      return { title: COPY.summary.blockers(blockers), role: "danger" };
    if (COPY.summary[noteState] && noteState !== "ready")
      return { title: COPY.summary[noteState], role: STATE_ROLE[noteState] };
    if (view.open.length)
      return { title: COPY.summary.toLook(view.open.length), role: "warning" };
    return { title: COPY.summary.ready, role: "success" };
  }
  if (running === 0) {
    if (isBenchmark && next === "run_unvalidated") {
      return {
        title: "Graded by the benchmark",
        rest: null,
        role: "neutral",
      };
    }
    const nextVerdict = next && COPY.nextVerdict[next];
    if (nextVerdict)
      return {
        title: nextVerdict.title,
        rest: COPY.verdictRest[noteState] ?? null,
        role: STATE_ROLE[noteState] ?? nextVerdict.role,
      };
    return {
      title: COPY.summary.cantStart,
      rest: COPY.verdictRest.allHeld(requested),
      role: "danger",
    };
  }
  const some = running < requested;
  return {
    title: some
      ? COPY.summary.willRunOf(running, requested)
      : COPY.summary.allWillRun(running),
    // Held-back scenarios are listed by reason under the row, so it only counts.
    rest: COPY.verdictRest[noteState] ?? null,
    role: STATE_ROLE[noteState] ?? (some ? "warning" : "success"),
  };
}

/**
 * Whether the picked agent, environment and scenario versions can run together: what isn't ready and why, its
 * fix, and a Re-check of the pair. The dialog owns the report; this says when a re-check is being sent.
 */
export default function ReadyToRunSection({
  envId,
  picks,
  keys = null,
  exclude = null,
  trials = 1,
  readiness,
  view,
  onSendingChange,
  onOpenAgentVersions,
  onGoToChat,
  planBlockers = [],
  planReadinessLines = [],
  canEdit = true,
  disabled = false,
  onAfterBlockerSave,
  onAfterRecheck,
  stale = false,
  nothingPicked = false,
  selection = null,
  notes = null,
  focus = null,
  runHeld = false,
  isBenchmark = false,
}) {
  const recheck = useRecheck(envId);
  const retryAgent = useRetryAgentVersion(envId);
  // Which line's button started the check, so that button shows it running.
  const [pressed, setPressed] = useState(null);
  // One line open at a time keeps the section short; the dialog body scrolls. Until one is picked, the first
  // blocker shows open.
  const [openArea, setOpenArea] = useState(undefined);
  // After an agent retry, until the report has been read again.
  const [refreshing, setRefreshing] = useState(false);
  const [savingBlocker, setSavingBlocker] = useState(false);
  const cardRef = useRef(null);
  const picksKey = JSON.stringify(picks || {});
  const agentId = readiness.data?.pairing?.agent_version?.id;
  const missing = useMissingCredentials(
    envId,
    agentId,
    picksKey,
    Boolean(view?.groups),
  );
  const sending =
    recheck.isPending ||
    retryAgent.isPending ||
    refreshing ||
    missing.checking ||
    savingBlocker;
  useEffect(() => {
    onSendingChange?.(sending);
  }, [sending, onSendingChange]);
  useEffect(() => () => onSendingChange?.(false), [onSendingChange]);
  // Other picks start with nothing open, nothing running and no answer from the last picks' re-check. The reset drops
  // the retry's onSettled, so what that clears is cleared here.
  const { reset: resetRecheck } = recheck;
  const { reset: resetRetry } = retryAgent;
  useEffect(() => {
    setPressed(null);
    setOpenArea(undefined);
    setRefreshing(false);
    resetRecheck();
    resetRetry();
  }, [picksKey, resetRecheck, resetRetry]);
  // Held back's Fix opens the line that fixes it and brings it into view.
  useEffect(() => {
    if (!focus?.area) return undefined;
    setOpenArea(focus.area);
    const frame = requestAnimationFrame(() =>
      cardRef.current
        ?.querySelector(`[data-area="${focus.area}"]`)
        ?.scrollIntoView({ block: "nearest", behavior: "smooth" }),
    );
    return () => cancelAnimationFrame(frame);
  }, [focus]);
  // A check of these picks that ends failed says so once, wherever the drawer is scrolled.
  const viewState = view?.state;
  const failedCount = view ? view.open.filter(isBlocked).length : 0;
  const checkingFor = useRef(null);
  useEffect(() => {
    if (checkingFor.current === picksKey && viewState === "failed")
      enqueueSnackbar(COPY.checksFailed(failedCount), { variant: "error" });
    checkingFor.current = viewState === "checking" ? picksKey : null;
  }, [viewState, picksKey, failedCount]);

  // What the plan says beside the check (held back, changed since proved) stays under the row in every state.
  const notesBox = (cardFollows) =>
    notes ? (
      <Box sx={{ pt: 0.5, pb: cardFollows ? 0 : 1.5 }}>{notes}</Box>
    ) : null;
  // The Readiness row alone, for the states with no report to show.
  const onlyRow = (value, action = null) => (
    <Box
      data-testid="ready-to-run"
      sx={{ borderTop: "1px solid", borderColor: "divider" }}
    >
      <PlanRow label={COPY.rowLabel} action={action}>
        {value}
      </PlanRow>
      {notesBox(false)}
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
    // A ready release has nothing to check: its run plays what was sealed.
    if (isReadinessNotApplicable(readiness.error)) return null;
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
    // The pick names scenarios this version lacks: the plan's note says which, and a retry can't help.
    if (readiness.error?.error === "scenario_selection_unknown") {
      return onlyRow(
        <Typography
          data-testid="ready-to-run-unknown-picks"
          sx={{ typography: "s1", color: "text.secondary" }}
        >
          {COPY.summary.unknownPicks}
        </Typography>,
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
        <Button variant="outlined"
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
        sx={{ borderTop: "1px solid", borderColor: "divider" }}
      >
        <Box role="progressbar" aria-busy="true" aria-label={COPY.title}>
          <PlanRowSkeleton label={COPY.rowLabel} width={96} />
        </Box>
        {notesBox(false)}
      </Box>
    );
  }

  // A re-check reads as running from the click, not from the next report.
  const checking = view.state === "checking" || sending;
  const dimSx = { ...lineSx, opacity: checking ? 0.5 : 1 };
  const runRecheck = (from = null) => {
    setPressed(from);
    retryAgent.reset();
    if (onAfterRecheck) {
      recheck.mutate(picks, { onSettled: () => onAfterRecheck() });
    } else {
      recheck.mutate(picks);
    }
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
  const hasPlanAdditions =
    planBlockers.length > 0 || planReadinessLines.length > 0;
  const planBlockerCheckIds = new Set(
    planBlockers
      .map((blocker) => BLOCKER_TO_CHECK_ID[blocker.code])
      .filter(Boolean),
  );
  const keepCapabilityLine = (line) =>
    !(line.rowId && planBlockerCheckIds.has(line.rowId));
  const visibleOpen = view.open.filter(keepCapabilityLine);
  const visibleLimits = view.limits.filter(keepCapabilityLine);
  const visibleGroups = view.groups
    ? Object.fromEntries(
        Object.entries(view.groups).map(([groupName, items]) => [
          groupName,
          items.filter(keepCapabilityLine),
        ]),
      )
    : null;
  const hasVisibleGroups = Boolean(
    visibleGroups &&
      Object.values(visibleGroups).some((items) => items.length > 0),
  );
  const renderedCapabilityCheckIds = new Set([
    ...planBlockerCheckIds,
    ...visibleOpen.map((line) => line.rowId).filter(Boolean),
    ...visibleLimits.map((line) => line.rowId).filter(Boolean),
  ]);
  const renderedAreaIds = new Set([
    ...visibleOpen.map((line) => line.area).filter(Boolean),
    ...visibleLimits.map((line) => line.area).filter(Boolean),
  ]);
  const renderedAreaLabels = new Set(
    [...renderedAreaIds].map((areaId) => areaLabel(areaId)),
  );
  const readyAreaSet = new Set(view.ready);
  const rowAreaById = new Map();
  (readiness.data?.areas || []).forEach((area) => {
    (area.rows || []).forEach((rowId) => {
      if (rowId && area.id) rowAreaById.set(rowId, area.id);
    });
  });
  const supportedCapabilityCheckIds = new Set(
    (readiness.data?.rows || [])
      .filter((row) => {
        if (!row?.id || row.status !== READINESS_LINE_STATUS.SUPPORTED) {
          return false;
        }
        const areaId = row.area || rowAreaById.get(row.id);
        return Boolean(areaId && readyAreaSet.has(areaId));
      })
      .map((row) => row.id),
  );
  const extraPlanReadinessLines = dedupeReadinessLines(
    planReadinessLines,
    renderedCapabilityCheckIds,
  ).filter((line) => {
    if (
      line.status === READINESS_LINE_STATUS.SUPPORTED &&
      supportedCapabilityCheckIds.has(line.check)
    ) {
      return false;
    }
    const lineLabel = formatReadinessCheckLabel(line.check);
    const lineAreaId = rowAreaById.get(line.check);
    if (
      lineAreaId &&
      renderedAreaIds.has(lineAreaId) &&
      lineLabel === areaLabel(lineAreaId)
    ) {
      return false;
    }
    if (renderedAreaLabels.has(lineLabel)) {
      return false;
    }
    return true;
  });
  const openBlockers = visibleOpen.filter(
    (line) =>
      isBlocked(line) && !(line.rowId && planBlockerCheckIds.has(line.rowId)),
  ).length;
  const blockers = planBlockers.length + openBlockers;
  // The first blocker with a fix to show, in the card's order; it starts open, and is the drawer's primary action
  // while nothing can run.
  const listed = visibleGroups
    ? [
        ...visibleGroups.needs_you,
        ...visibleGroups.builder,
        ...visibleGroups.recheck,
      ]
    : visibleOpen;
  const firstFix = listed.find(
    (line) =>
      isBlocked(line) &&
      line.fix &&
      (!line.progress || line.progress.state === "could_not_fix"),
  );
  const shownArea = openArea === undefined ? firstFix?.area ?? null : openArea;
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
  const suppressUncheckedNote =
    hasPlanAdditions &&
    !readiness.data?.validation &&
    !(readiness.data?.areas?.length > 0);
  let noteState =
    suppressUncheckedNote && view.state === "unchecked" ? null : view.state;
  if (checking) noteState = "checking";
  else if (refusal) noteState = "refused";
  else if (cantCheck) noteState = "unavailable";
  else if (alreadyChecked) noteState = "alreadyChecked";
  const note = noteState
    ? stateText(
        noteState,
        refusal ? refusalText(refusal, "") : view.stateReason,
      )
    : null;

  const renderLine = (line, chatFix = null) => {
    const asksValues = Boolean(view.groups) && line.fix?.type === "preflight";
    const toggle = () =>
      setOpenArea(shownArea === line.area ? null : line.area);
    return (
      <ReadinessLine
        key={line.area}
        line={line}
        envId={envId}
        picks={picks}
        keys={keys}
        exclude={exclude}
        trials={trials}
        report={view.computedAt}
        open={shownArea === line.area}
        primary={runHeld && line.area === firstFix?.area}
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

  const limitCount =
    visibleLimits.length + (view.grading.notGradable > 0 ? 1 : 0);
  // The card shows only while there is something to do, to know, or the check has something to say.
  const showCard =
    checking ||
    Boolean(note) ||
    visibleOpen.length > 0 ||
    hasVisibleGroups ||
    limitCount > 0 ||
    planBlockers.length > 0 ||
    extraPlanReadinessLines.length > 0;
  const verdict = verdictOf({
    selection,
    checking,
    blockers,
    view,
    noteState,
    isBenchmark,
  });
  const allReady =
    visibleOpen.length === 0 &&
    visibleLimits.length === 0 &&
    planBlockers.length === 0;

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
            <Button variant="outlined"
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

        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          minWidth={0}
          data-testid="readiness-summary"
        >
          <StatusBadge
            status={noteState}
            role={verdict.role}
            label={verdict.title}
            variant="dot"
            sx={{ flexShrink: 0 }}
          />
          {verdict.rest && (
            <Typography
              noWrap
              sx={{ typography: "s1", color: "text.tertiary", minWidth: 0 }}
            >
              {`· ${verdict.rest}`}
            </Typography>
          )}
          {readyLabels.length > 0 && (
            <CustomTooltip
              show
              size="small"
              arrow
              title={COPY.moreReady(readyLabels, allReady)}
            >
              <Box
                component="span"
                aria-label={COPY.moreReady(readyLabels, allReady)}
                sx={{ display: "inline-flex", flexShrink: 0 }}
              >
                <Iconify
                  icon="solar:info-circle-linear"
                  width={13}
                  sx={{ color: "text.disabled" }}
                />
              </Box>
            </CustomTooltip>
          )}
        </Stack>
      </PlanRow>
      {notesBox(showCard)}
      <Collapse in={showCard} unmountOnExit>
        <Box sx={{ pt: notes ? 1 : 0.5, pb: 1.5 }}>
          <Box ref={cardRef} sx={boxSx}>
            {card()}
          </Box>
        </Box>
      </Collapse>
    </Box>
  );

  // Stated limits never hold a run: plain lines in the card, after what there is to fix.
  function limitRows() {
    return (
      <>
        {visibleLimits.map((line) => (
          <Stack
            key={line.area}
            direction="row"
            spacing={1}
            alignItems="flex-start"
            data-testid="known-limit"
            sx={dimSx}
          >
            <StatusBadge
              status={line.status}
              // The status in words too, never the dot's colour alone.
              label={`${areaLabel(line.area)}: ${runStatusOf(line.status).label}`}
              variant="dot"
              sx={{ flexShrink: 0 }}
            />
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                minWidth: 0,
                flex: 1,
              }}
            >
              {line.reason}
            </Typography>
          </Stack>
        ))}
        {view.grading.notGradable > 0 && (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            data-testid="known-limit"
            sx={dimSx}
          >
            <StatusBadge
              status="partial"
              label={COPY.areas.grading}
              variant="dot"
              sx={{ flexShrink: 0 }}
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
    const blockedFromStarting =
      blockers > 0 || view.holdsRun || runHeld || selection?.running === 0;
    const heldSubtitle = verdict.rest
      ? asLine(verdict.rest)
      : selection?.running === 0
        ? COPY.nothingCanRun
        : COPY.runHeld;
    const cardSubtitle = checking
      ? COPY.checkingPair
      : blockers > 0
        ? COPY.blockers(blockers)
        : blockedFromStarting
          ? heldSubtitle
          : COPY.blockers(blockers);
    return (
      <>
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ px: 1.5, py: 1 }}
        >
          <Typography noWrap sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
            <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
              {blockedFromStarting ? COPY.cantStartTitle : COPY.title}
            </Box>
            <Box component="span" sx={{ color: "text.secondary" }}>
              {` · ${cardSubtitle}`}
            </Box>
          </Typography>
          <Button
            size="small"
            variant="outlined"
            disabled={checking || disabled}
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
        {planBlockers.length > 0 && (
          <RunPlanBlockersList
            envId={envId}
            blockers={planBlockers}
            busy={checking}
            disabled={disabled}
            canEdit={canEdit}
            onAfterSave={onAfterBlockerSave}
            onOpenAgentVersions={onOpenAgentVersions}
            onSavingChange={setSavingBlocker}
          />
        )}
        {visibleGroups
          ? hasVisibleGroups && (
              <FixGroups
                envId={envId}
                picks={picks}
                groups={visibleGroups}
                checking={checking}
                renderLine={renderLine}
                onRecheck={() => runRecheck()}
                onGoToChat={onGoToChat}
              />
            )
          : visibleOpen.map((line) => renderLine(line))}
        {limitRows()}
        {extraPlanReadinessLines.length > 0 && (
          <RunPlanReadinessRows
            readinessLines={extraPlanReadinessLines}
            busy={checking}
          />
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

ReadyToRunSection.propTypes = {
  envId: PropTypes.string,
  picks: PropTypes.object,
  keys: PropTypes.arrayOf(PropTypes.string),
  // The whole suite but these, when keys is null.
  exclude: PropTypes.arrayOf(PropTypes.string),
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
  planBlockers: PropTypes.arrayOf(
    PropTypes.shape({
      code: PropTypes.string.isRequired,
      field: PropTypes.string,
      message: PropTypes.string.isRequired,
      fix: PropTypes.string,
    }),
  ),
  planReadinessLines: PropTypes.arrayOf(
    PropTypes.shape({
      check: PropTypes.string.isRequired,
      status: PropTypes.string.isRequired,
      detail: PropTypes.string,
    }),
  ),
  canEdit: PropTypes.bool,
  disabled: PropTypes.bool,
  onAfterBlockerSave: PropTypes.func,
  onAfterRecheck: PropTypes.func,
  // The report is the last pick's while a changed pick of scenarios is read: shown dimmed.
  stale: PropTypes.bool,
  // No scenario is picked, so there is nothing to ask readiness about.
  nothingPicked: PropTypes.bool,
  // The report's selection: how many of the picked scenarios run.
  selection: PropTypes.shape({
    running: PropTypes.number,
    requested: PropTypes.number,
    next: PropTypes.oneOf(Object.keys(COPY.nextVerdict)),
    held_back: PropTypes.shape({ count: PropTypes.number }),
  }),
  // What sits between the row and the card: the held-back scenarios.
  notes: PropTypes.node,
  // {area} → open that line and bring it into view; a new object each time it's asked.
  focus: PropTypes.shape({ area: PropTypes.string }),
  // Nothing picked can run, so Run is off and the first fix is the drawer's primary button.
  runHeld: PropTypes.bool,
  isBenchmark: PropTypes.bool,
};
