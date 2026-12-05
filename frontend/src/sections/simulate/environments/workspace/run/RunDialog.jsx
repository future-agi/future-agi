import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import CustomTooltip from "src/components/tooltip";
import { CAPABILITY, useCapabilities } from "src/hooks/useCapabilities";
import {
  VERSION_PIECES,
  isVersioningDisabled,
  currentLockedVersion,
  useDrafts,
  useEnvironmentVersions,
  useRunPlan,
  useSuiteMembers,
} from "src/api/simulate-environments/versions";
import {
  useReadiness,
  useRereadWhenDefaultsMove,
} from "src/api/simulate-environments/readiness";
import {
  fixIsActive,
  useFixRun,
} from "src/api/simulate-environments/readinessFix";
import { DRAFTS_COPY, RUN_DIALOG_COPY as COPY } from "../workspace.constants";
import {
  inlineRunError,
  isRunNotCreatedError,
  planRefusal,
  seedRefusal,
} from "./runErrors";
import {
  LIVE_RUN_PLAN_COPY,
  READINESS_LINE_STATUS,
  READINESS_LINE_STATUS_ROLE,
  RUN_SUBMIT_OUTCOME,
  formatExecutionLimits,
} from "./liveRunPlan.constants";
import RunPlanChecksSection from "./RunPlanChecksSection";
import RunSubmitOutcomeBanner from "./RunSubmitOutcomeBanner";
import RunBlockedLine from "./RunBlockedLine";
import RunPlanDrawer from "./RunPlanDrawer";
import RunPlanNote from "./RunPlanNote";
import RunSeedLine from "./RunSeedLine";
import { runsProblem, useMaxRuns } from "../scenarios/trialsLimits";
import { named } from "../agents/agentVersionStatus";
import HeldBackBox from "./HeldBackBox";
import ChangedSinceProvedBox from "./ChangedSinceProvedBox";
import ReadyToRunSection from "./readiness/ReadyToRunSection";
import SwitchPrompt from "./readiness/SwitchPrompt";
import {
  READY_TO_RUN_COPY,
  RUN_PLAN_COPY,
} from "./readiness/readiness.constants";
import { readinessView } from "./readiness/readinessView";

// The run plan's warning that saved changes moved what some scenarios are graded on since they were proved.
const CHANGED_SINCE_PROVED = "scenarios_need_revalidation";

// Only versions a run can take are offered: an active environment or scenario
// version, an agent version the server marks pickable (its check passed), and
// always the default.
const PICKABLE = VERSION_PIECES;
const offered = (piece, version) =>
  version.isDefault ||
  (piece === "agent" ? version.pickable : version.status === "active");

// The one red line, kept for what stops the run.
const STOP_SX = { typography: "s3", color: "error.main" };
const SPLITS = ["train", "test"];
const ALL = "all";

const optionLabel = (version) =>
  version.isDefault ? `${named(version)} (${COPY.default})` : named(version);

/**
 * Pick the agent, environment and scenario versions a run uses, see what to
 * watch out for, and start it with the versions shown here. While the server
 * offers Fix, what isn't ready can be sent to the builder chat from here. When
 * the picked pair is locked, the run can take its train or test split.
 */
export default function RunDialog({
  open,
  env,
  scenarioIds,
  trials = 1,
  initialPicks,
  initialSeed = null,
  onClose,
  onOpenAgentVersions,
  onGoToChat,
  onReviewChanges,
  onSubmit,
  submitting = false,
  error = null,
  submitOutcome = null,
  onFindSubmittedRun,
  findingSubmittedRun = false,
  findSubmittedRunError = null,
  onOpenRunsTab,
  canEdit = true,
  liveViewEnabled: liveViewEnabledProp,
  executionLimits = null,
  request,
  collapsed = false,
  onCollapsedChange,
  overBeside = false,
}) {
  const capabilities = useCapabilities();
  const liveViewEnabled =
    liveViewEnabledProp ??
    capabilities?.data?.features?.[CAPABILITY.SIMULATE_LIVE_VIEW]?.allowed ===
      true;
  const benchmarkLockedRepeats =
    env?.benchmarkRelease?.isLocked && env?.benchmarkRelease?.repeats > 0
      ? env.benchmarkRelease.repeats
      : null;
  const effectiveTrials = benchmarkLockedRepeats ?? trials;
  const versions = useEnvironmentVersions(env?.id, { enabled: open });
  const { data } = versions;
  const versioned = Boolean(env?.versioning?.enabled);
  const lookupFailed = versioned && versions.isError;
  const versionsReady =
    !versions.isLoading && (!versioned || (Boolean(data) && !lookupFailed));
  const { data: drafts } = useDrafts(env?.id, {
    enabled: open && Boolean(env?.versioning?.enabled),
  });
  const maxRuns = useMaxRuns();
  const [overrides, setOverrides] = useState(() =>
    Object.fromEntries(
      PICKABLE.filter((piece) => initialPicks?.[piece]).map((piece) => [
        piece,
        initialPicks[piece],
      ]),
    ),
  );
  // The split the user wants; it applies only while the picked pair is locked.
  const [split, setSplit] = useState(() => {
    const initialSplit = initialPicks?.split || null;
    if (env?.benchmarkRelease?.testOnly && initialSplit === "train") {
      return null;
    }
    return initialSplit;
  });
  const [splitTouched, setSplitTouched] = useState(false);
  // A re-run's versions stay picked once their plan resolves: "checking" until
  // then, "fellBack" to the defaults when they can't run now.
  const [rerun, setRerun] = useState(() =>
    PICKABLE.some((piece) => initialPicks?.[piece]) ? "checking" : "done",
  );
  // Only the re-run's agent version fell back; its other versions are kept.
  const [agentFellBack, setAgentFellBack] = useState(false);
  // A refusal stays shown until the user changes a pick.
  const [dismissedError, setDismissedError] = useState(null);
  // Empty keeps the environment's seed; sent as typed so the server validates it.
  const [seed, setSeed] = useState(() => initialSeed ?? "");
  const seedValue = seed.trim() || null;
  // Per piece, the fix's saved version whose switch prompt was turned down.
  const [kept, setKept] = useState({});

  const options = useMemo(
    () =>
      Object.fromEntries(
        VERSION_PIECES.map((piece) => [
          piece,
          (data?.[piece] || []).filter((version) => offered(piece, version)),
        ]),
      ),
    [data],
  );
  const defaultId = (piece) => data?.defaults?.[piece]?.id || null;
  // A pick that is no longer an active version falls back to the default.
  const selected = Object.fromEntries(
    VERSION_PIECES.map((piece) => {
      const pick = PICKABLE.includes(piece) ? overrides[piece] : null;
      const valid = pick && options[piece].some((one) => one.id === pick);
      return [piece, valid ? pick : defaultId(piece)];
    }),
  );
  const picks = Object.fromEntries(
    PICKABLE.filter(
      (piece) => selected[piece] && selected[piece] !== defaultId(piece),
    ).map((piece) => [piece, selected[piece]]),
  );

  const suite = options.suite.find((one) => one.id === selected.suite);
  const runAll = scenarioIds === undefined;
  const lockedVersion = currentLockedVersion(
    data?.lockedVersions,
    selected.environment,
    selected.suite,
  );
  const runSplit = lockedVersion ? split : null;
  // Run-all names no scenarios: the server runs the picked suite whole, or the
  // split's scenarios of it. With versioning on that is a saved version, whose
  // scenarios say how many run.
  const needsMembers =
    runAll &&
    !runSplit &&
    Boolean(picks.suite || (env?.versioning?.enabled && selected.suite));
  const membersWanted = Boolean(selected.suite) && (!runAll || needsMembers);
  const members = useSuiteMembers(env?.id, selected.suite, {
    enabled: open && membersWanted,
  });
  const memberKeys = members.data?.map((member) => member.scenario_key);
  const missing =
    !runAll && memberKeys
      ? scenarioIds.filter((key) => !memberKeys.includes(key))
      : [];
  // Selected scenarios the picked suite lacks are skipped.
  const runIds = runAll
    ? undefined
    : scenarioIds.filter((key) => !missing.includes(key));

  const plan = useRunPlan(env?.id, picks, {
    enabled: open && versionsReady,
    scenarioKeys: runIds ?? null,
    split: runSplit,
    ...(liveViewEnabled ? { trials } : {}),
  });
  const allWarnings = plan.data?.warnings || [];
  const changed = allWarnings.filter(
    (one) => one.code === CHANGED_SINCE_PROVED,
  );
  const warnings = allWarnings.filter(
    (one) => one.code !== CHANGED_SINCE_PROVED,
  );
  // A whole split runs the scenarios its plan names: the lock's, less those the
  // run can't play now.
  const splitKeys =
    runAll && runSplit ? plan.data?.scenario_keys ?? null : null;
  // What readiness holds back for these picks and scenarios, and how many run.
  const selectionKeys = runIds ?? splitKeys;
  // A selection is asked about only once settled: the suite's scenarios loaded and at least one picked, else the
  // server refuses the keys. A split waits for its plan.
  let selectionSettled = runAll;
  if (runAll && runSplit) selectionSettled = Boolean(splitKeys?.length);
  else if (!runAll)
    selectionSettled =
      !(membersWanted && !memberKeys) && selectionKeys.length > 0;
  const readiness = useReadiness(env?.id, picks, {
    keys: selectionKeys,
    trials: effectiveTrials,
    enabled: open && versioned && versionsReady && selectionSettled,
  });
  const selection = readiness.data?.selection;
  const readyView = useMemo(
    () => (readiness.data ? readinessView(readiness.data) : null),
    [readiness.data],
  );
  useRereadWhenDefaultsMove(env?.id, data?.defaults);
  const fixOffered = Boolean(readyView?.groups);
  const fixRun =
    useFixRun(env?.id, { enabled: open && fixOffered }).data ?? null;
  const fixActive = fixIsActive(fixRun);
  // From a Re-check click until the server says it is checking, Run waits too.
  const [sendingCheck, setSendingCheck] = useState(false);
  const refusedPlan = planRefusal(plan.error);
  const planFailed =
    plan.isError &&
    !plan.data &&
    !refusedPlan &&
    !isVersioningDisabled(plan.error);

  useEffect(() => {
    if (rerun !== "checking" || !data || !versionsReady) return;
    const stale = PICKABLE.filter(
      (piece) =>
        overrides[piece] &&
        !options[piece].some((one) => one.id === overrides[piece]),
    );
    // The server refusing only the agent pick is a stale agent too.
    const agentRefused =
      refusedPlan?.error === "version_not_pickable" &&
      refusedPlan?.piece === "agent" &&
      Boolean(overrides.agent);
    if (agentRefused && !stale.includes("agent")) stale.push("agent");
    if (stale.length === 1 && stale[0] === "agent") {
      // The environment and scenario versions are still checked together.
      setOverrides(({ agent, ...kept }) => kept);
      setAgentFellBack(true);
    } else if (stale.length || refusedPlan) {
      setOverrides({});
      setSplit(null);
      setAgentFellBack(false);
      setRerun("fellBack");
    } else if (plan.data || plan.isError) {
      // A plan that failed on the server keeps the re-run's versions.
      setRerun(agentFellBack ? "fellBack" : "done");
    }
  }, [
    rerun,
    versionsReady,
    data,
    options,
    overrides,
    agentFellBack,
    refusedPlan,
    plan.data,
    plan.isError,
  ]);

  let blocked = null;
  if (runAll && runSplit && lockedVersion[runSplit] === 0) {
    blocked = COPY.split.empty(runSplit);
  } else if (needsMembers && memberKeys?.length === 0) {
    blocked = COPY.emptySuite(named(suite));
  } else if (!runAll && scenarioIds.length > 0 && runIds.length === 0) {
    blocked = COPY.noneInSuite(named(suite));
  }
  if (!blocked && runIds)
    blocked = runsProblem(runIds.length, effectiveTrials, maxRuns);
  const planReadinessLines = liveViewEnabled
    ? plan.data?.readiness_lines || []
    : [];
  const planBlockers = liveViewEnabled ? plan.data?.blockers || [] : [];
  const hasPlanBlockers = planBlockers.length > 0;
  const hasPlanChecks =
    planReadinessLines.length > 0 || planBlockers.length > 0;
  // Tools that reach production are blocked in this controlled test.
  const blockedTools = plan.data ? plan.data.blocked_tools : [];
  if (
    !blocked &&
    plan.data &&
    !plan.data.runnable &&
    (!liveViewEnabled || blockedTools.length > 0 || !hasPlanBlockers)
  ) {
    blocked = COPY.allBlocked(blockedTools.map((entry) => entry.tool));
  }
  // With `next` set, a run of unproved cases starts their check or runs them unvalidated, so it isn't held.
  if (
    !blocked &&
    selection?.held_back?.count > 0 &&
    selection.running === 0 &&
    !selection.next
  )
    blocked = COPY.allHeld;

  // A check of the pair started meanwhile: once Ready to run reads it, it says so, and once the check ends its
  // refusal no longer applies.
  const pairChecking = readyView?.state === "checking";
  const wasChecking = useRef(false);
  useEffect(() => {
    if (
      wasChecking.current &&
      !pairChecking &&
      error?.error === "pair_validating"
    )
      setDismissedError(error);
    wasChecking.current = pairChecking;
  }, [pairChecking, error]);
  const submitError =
    error &&
    error !== dismissedError &&
    !(pairChecking && error.error === "pair_validating")
      ? inlineRunError(error)
      : null;
  const seedError = submitError ? seedRefusal(submitError) : null;
  // A re-run's refused versions fall back to the defaults instead.
  const shownError =
    (seedError ? null : submitError) ||
    (rerun === "checking" ? null : refusedPlan);
  const pickerError =
    shownError?.error === "version_not_pickable" &&
    VERSION_PIECES.includes(shownError.piece)
      ? shownError.piece
      : null;
  const dialogError = shownError && !pickerError ? shownError : null;
  const errorText = shownError
    ? shownError.message ||
      shownError.detail ||
      COPY.errors[shownError.error] ||
      COPY.refused
    : null;

  const notCreatedError =
    liveViewEnabled &&
    error &&
    error !== dismissedError &&
    isRunNotCreatedError(error)
      ? error
      : null;
  const isSubmitUnconfirmed =
    liveViewEnabled &&
    submitOutcome?.code === RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED;
  const blockedForLivePlan =
    Boolean(blocked) ||
    (Boolean(plan.data) && !plan.data.runnable) ||
    hasPlanBlockers ||
    Boolean(readyView?.holdsRun) ||
    selection?.running === 0;

  let runnableScenarioCount = null;
  if (liveViewEnabled) {
    if (blockedForLivePlan) {
      runnableScenarioCount = 0;
    } else if (Number.isInteger(selection?.running)) {
      runnableScenarioCount = selection.running;
    } else if (Number.isInteger(plan.data?.conversations) && trials > 0) {
      runnableScenarioCount = Math.floor(plan.data.conversations / trials);
    } else if (!runAll && Array.isArray(runIds)) {
      runnableScenarioCount = Math.max(
        0,
        runIds.length - (plan.data?.held_back ?? 0),
      );
    } else if (runAll && runSplit && Array.isArray(splitKeys)) {
      runnableScenarioCount = Math.max(
        0,
        splitKeys.length - (plan.data?.held_back ?? 0),
      );
    } else if (Array.isArray(memberKeys)) {
      runnableScenarioCount = Math.max(
        0,
        memberKeys.length - (plan.data?.held_back ?? 0),
      );
    }
  }

  const effectiveCallTimeoutSeconds =
    executionLimits?.callTimeoutSeconds ?? null;
  const effectiveJobMaxDurationSeconds =
    executionLimits?.jobMaxDurationSeconds ??
    env?.endConditions?.max_duration_seconds ??
    null;
  const effectiveMaxTurns =
    executionLimits?.maxTurns ?? env?.endConditions?.max_turns ?? null;
  const executionLimitsText = liveViewEnabled
    ? formatExecutionLimits({
        callTimeoutSeconds: effectiveCallTimeoutSeconds,
        maxTurns: effectiveMaxTurns,
        jobMaxDurationSeconds: effectiveJobMaxDurationSeconds,
      })
    : null;

  let conversationsCount = null;
  if (liveViewEnabled) {
    if (blockedForLivePlan) {
      conversationsCount = 0;
    } else if (Number.isInteger(selection?.running)) {
      conversationsCount = selection.running * trials;
    } else if (Number.isInteger(plan.data?.conversations)) {
      conversationsCount = plan.data.conversations;
    } else if (runnableScenarioCount != null) {
      conversationsCount = runnableScenarioCount * trials;
    }
  }

  const canSubmit =
    !submitting &&
    versionsReady &&
    rerun === "done" &&
    // A failed plan leaves blocking to the run's own refusal.
    (Boolean(plan.data) || planFailed) &&
    !refusedPlan &&
    !blocked &&
    !hasPlanBlockers &&
    !isSubmitUnconfirmed &&
    (!liveViewEnabled || runnableScenarioCount !== 0) &&
    !seedError &&
    // The server refuses a run while the pair is checked or after its check failed; the section says which.
    !readyView?.holdsRun &&
    !sendingCheck &&
    !(!runAll && members.isLoading) &&
    (!needsMembers || memberKeys?.length > 0);

  // With readiness, the button says how many run; held ones are never sent, so nothing reads "anyway".
  let runLabel = warnings.length ? COPY.runAnyway : COPY.run;
  // Nothing to run keeps the plain label; the blocked line says why.
  if (selection?.running > 0) runLabel = COPY.runCount(selection.running);
  if (liveViewEnabled && runnableScenarioCount != null) {
    runLabel = COPY.runCount(runnableScenarioCount);
  }
  if (notCreatedError) runLabel = LIVE_RUN_PLAN_COPY.tryAgain;
  if (submitting) runLabel = COPY.starting;

  const pick = (piece, id) => {
    // While Fix is offered, a pick on the default follows it when the default moves; otherwise a pick stays pinned.
    setOverrides(({ [piece]: _, ...rest }) =>
      fixOffered && id === defaultId(piece) ? rest : { ...rest, [piece]: id },
    );
    setDismissedError(error);
    setRerun("done");
  };

  const submit = () => {
    if (!canSubmit) return;
    // An agent default can exist before the environment and suite are built.
    // Until both defaults exist, send only the user's explicit picks. A
    // release-backed default (an environment started from a prebuilt one) is
    // never pickable: the server runs its releases and refuses any pin of them.
    // This reads `pickable` differently from `offered` above on purpose: an
    // agent version is pickable only when the server says true, while an
    // environment or suite default carries `pickable: null` unless it is a
    // release, so only an explicit false rules it out.
    const pinnable = (version) =>
      Boolean(version) && version.pickable !== false;
    const canPinRuns =
      pinnable(data?.defaults?.environment) && pinnable(data?.defaults?.suite);
    const resolvedPicks = canPinRuns ? selected : picks;
    if (benchmarkLockedRepeats != null) {
      onSubmit?.(
        picks,
        runIds,
        resolvedPicks,
        seedValue,
        runSplit,
        effectiveTrials,
      );
      return;
    }
    onSubmit?.(picks, runIds, resolvedPicks, seedValue, runSplit);
  };

  // Older picks of the pieces a fix saved new versions of.
  const switchTargets = !fixOffered
    ? []
    : ["environment", "suite"].flatMap((piece) => {
        const savedId = fixRun?.saved?.[piece]?.id;
        const picked = options[piece].find((one) => one.id === picks[piece]);
        const saved = options[piece].find((one) => one.id === savedId);
        const older =
          picked &&
          saved &&
          new Date(picked.createdAt) < new Date(saved.createdAt);
        return older && kept[piece] !== saved.id ? [{ piece, saved }] : [];
      });
  // A draft the fix itself left is the fix; a later edit is someone else's.
  const draftsFromFix =
    fixRun?.state === "done" &&
    fixRun.draft &&
    drafts?.pieces?.every(
      (piece) =>
        new Date(drafts[piece].updatedAt || 0) <= new Date(fixRun.finished_at),
    );
  const draftsNote = () => {
    if (fixOffered && drafts.stale) return RUN_PLAN_COPY.draftStale;
    if (fixOffered && draftsFromFix) return RUN_PLAN_COPY.draftFix;
    return DRAFTS_COPY.notInRun;
  };
  // A re-run's split that its versions can no longer take.
  const splitDropped =
    Boolean(initialPicks?.split) &&
    !splitTouched &&
    rerun !== "checking" &&
    Boolean(data) &&
    !runSplit;

  const availableSplits = env?.benchmarkRelease?.testOnly
    ? SPLITS.filter((one) => one !== "train")
    : SPLITS;

  const splitField = lockedVersion && (
    <TextField
      select
      fullWidth
      size="small"
      label={COPY.split.label}
      value={runSplit || ALL}
      onChange={(e) => {
        setSplit(e.target.value === ALL ? null : e.target.value);
        setSplitTouched(true);
        setDismissedError(error);
      }}
      disabled={submitting}
      InputLabelProps={{ shrink: true }}
    >
      <MenuItem value={ALL}>{COPY.split.all}</MenuItem>
      {availableSplits.map((one) => (
        <MenuItem key={one} value={one}>
          {COPY.split.option(one, lockedVersion[one])}
        </MenuItem>
      ))}
    </TextField>
  );

  const pickerField = (piece) => (
    <Stack key={piece} direction="row" spacing={1.5} alignItems="flex-start">
      <Typography
        component="label"
        id={`run-pick-${piece}-label`}
        htmlFor={`run-pick-${piece}`}
        sx={{
          typography: "s3",
          color: "text.secondary",
          width: 96,
          flexShrink: 0,
          pt: 0.75,
        }}
      >
        {RUN_PLAN_COPY.pickers[piece]}
      </Typography>
      <TextField
        id={`run-pick-${piece}`}
        select
        fullWidth
        size="small"
        value={selected[piece] || ""}
        onChange={(e) => pick(piece, e.target.value)}
        disabled={!options[piece].length || submitting || rerun === "fellBack"}
        SelectProps={{
          labelId: `run-pick-${piece}-label`,
          displayEmpty: true,
          renderValue: (id) => {
            const version = options[piece].find((one) => one.id === id);
            return version ? optionLabel(version) : COPY.none;
          },
        }}
        error={pickerError === piece}
        helperText={pickerError === piece ? errorText : undefined}
        sx={{ "& .MuiInputBase-root": { typography: "s2" } }}
      >
        {options[piece].map((version) => (
          <MenuItem key={version.id} value={version.id}>
            {optionLabel(version)}
          </MenuItem>
        ))}
      </TextField>
    </Stack>
  );

  const scenarioLine = () => {
    const repeats =
      effectiveTrials > 1 ? ` ${COPY.trials(effectiveTrials)}` : "";
    const lockNote = benchmarkLockedRepeats
      ? " · Locked by benchmark release"
      : "";
    if (blocked) return null;
    const selectedTotal = !runAll
      ? runIds.length
      : runSplit
        ? splitKeys?.length ?? lockedVersion[runSplit]
        : memberKeys?.length ?? null;
    const describesSelectionOnly =
      liveViewEnabled &&
      (blockedForLivePlan ||
        (!plan.data && !selection) ||
        (plan.data?.held_back ?? 0) > 0 ||
        (selection?.held_back?.count ?? 0) > 0 ||
        (Number.isInteger(runnableScenarioCount) &&
          Number.isInteger(selectedTotal) &&
          runnableScenarioCount < selectedTotal));
    if (!runAll) {
      const line = describesSelectionOnly
        ? LIVE_RUN_PLAN_COPY.selectedScenarios(runIds.length)
        : COPY.selectedScenarios(runIds.length);
      return `${line}${repeats}${lockNote}`;
    }
    if (runSplit) {
      const splitCount = splitKeys?.length ?? lockedVersion[runSplit];
      const line = describesSelectionOnly
        ? LIVE_RUN_PLAN_COPY.selectedSplit(
            runSplit,
            splitCount,
            lockedVersion.label,
          )
        : COPY.split.line(runSplit, splitCount, lockedVersion.label);
      return `${line}${repeats}${lockNote}`;
    }
    if (!selected.suite) return null;
    if (!needsMembers) {
      const line = describesSelectionOnly
        ? LIVE_RUN_PLAN_COPY.selectedAllCurrentScenarios(named(suite))
        : COPY.allCurrentScenarios(named(suite));
      return `${line}${repeats}${lockNote}`;
    }
    if (members.isLoading) return COPY.membersLoading;
    if (!memberKeys) return null;
    const line = describesSelectionOnly
      ? LIVE_RUN_PLAN_COPY.selectedAllScenarios(memberKeys.length, named(suite))
      : COPY.allScenarios(memberKeys.length, named(suite));
    return `${line}${repeats}${lockNote}`;
  };

  // The held-back box names every reason, the blocked tools' among them.
  const showIntegratedReadiness =
    versioned &&
    !isVersioningDisabled(readiness.error) &&
    (Boolean(readyView) ||
      readiness.isLoading ||
      (readiness.isError && (!liveViewEnabled || !hasPlanChecks)));

  const blockedToolLines = plan.data && !selection?.held_back?.count && (
    <RunBlockedLine
      blockedTools={blockedTools}
      heldBack={plan.data.held_back}
    />
  );

  const selectedScenarioTotal = Number.isInteger(selection?.requested)
    ? selection.requested
    : !runAll && Array.isArray(runIds)
      ? runIds.length
      : runAll && runSplit
        ? splitKeys?.length ?? lockedVersion?.[runSplit] ?? 0
        : Array.isArray(memberKeys)
          ? memberKeys.length
          : 0;
  const cantStartReason =
    planBlockers[0]?.message ||
    readyView?.stateReason ||
    readyView?.open?.find(
      (item) => item.status === READINESS_LINE_STATUS.BLOCKED,
    )?.reason ||
    blocked ||
    null;
  const showCantStartSummary = Boolean(
    liveViewEnabled &&
      blockedForLivePlan &&
      (hasPlanBlockers ||
        readyView?.holdsRun ||
        selection?.held_back?.count > 0),
  );
  const topHeldBackBox = Boolean(
    showCantStartSummary && selection?.held_back?.count > 0,
  );
  const fallbackHeldBackCount =
    showCantStartSummary && !topHeldBackBox
      ? plan.data?.held_back > 0
        ? plan.data.held_back
        : selectedScenarioTotal
      : 0;

  const body = (close) => {
    if (versions.isLoading) {
      return <ContentSkeleton variant="panel" rows={2} label={COPY.loading} />;
    }
    if (lookupFailed) {
      return (
        <RunPlanNote
          severity="warning"
          action={
            <Button
              size="small"
              color="inherit"
              onClick={() => versions.refetch()}
            >
              {COPY.retryPlan}
            </Button>
          }
        >
          {COPY.loadError}
        </RunPlanNote>
      );
    }
    if (!data) {
      return (
        <>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {isVersioningDisabled(versions.error)
              ? COPY.disabled
              : COPY.loadError}
          </Typography>
          {blockedToolLines}
        </>
      );
    }
    const line = scenarioLine();
    return (
      <>
        <Stack spacing={1}>
          {PICKABLE.map(pickerField)}
          {splitField}
        </Stack>
        {switchTargets.map(({ piece, saved }) => (
          <SwitchPrompt
            key={piece}
            envId={env.id}
            piece={piece}
            picks={picks}
            saved={saved}
            // Another suite may hold scenarios this one lacks.
            keys={piece === "suite" ? scenarioIds ?? null : selectionKeys}
            trials={effectiveTrials}
            enabled={selectionSettled}
            onSwitch={() => pick(piece, saved.id)}
            onKeep={() => setKept((all) => ({ ...all, [piece]: saved.id }))}
          />
        ))}
        {rerun === "fellBack" && (
          <RunPlanNote
            severity="warning"
            data-testid="rerun-fallback"
            action={
              <Button
                size="small"
                color="inherit"
                onClick={() => {
                  setOverrides(selected);
                  setRerun("done");
                }}
              >
                {COPY.acceptVersions}
              </Button>
            }
          >
            {agentFellBack ? COPY.rerunAgentFallback : COPY.rerunFallback}
          </RunPlanNote>
        )}
        {splitDropped && (
          <Alert severity="info" data-testid="rerun-split-fallback">
            {COPY.split.rerunFallback}
          </Alert>
        )}
        {line && (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {line}
          </Typography>
        )}
        {showCantStartSummary && (
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="center"
            data-testid="run-plan-cant-start-summary"
          >
            <Typography
              sx={{
                typography: "s3",
                color: "text.secondary",
                width: 96,
                flexShrink: 0,
              }}
            >
              {LIVE_RUN_PLAN_COPY.readinessSummaryLabel}
            </Typography>
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="center"
              sx={{ minWidth: 0, flex: 1 }}
            >
              <Box sx={{ flexShrink: 0 }}>
                <StatusBadge
                  status={READINESS_LINE_STATUS.BLOCKED}
                  role={
                    READINESS_LINE_STATUS_ROLE[READINESS_LINE_STATUS.BLOCKED]
                  }
                  label={LIVE_RUN_PLAN_COPY.cantStartTitle}
                  variant="dot"
                />
              </Box>
              {cantStartReason && (
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    minWidth: 0,
                  }}
                >
                  {`· ${cantStartReason}`}
                </Typography>
              )}
            </Stack>
          </Stack>
        )}
        {topHeldBackBox && (
          <HeldBackBox
            shownRows={readyView?.open.map((item) => item.rowId)}
            selection={selection}
          />
        )}
        {fallbackHeldBackCount > 0 && (
          <Box
            data-testid="run-plan-held-back-summary"
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              p: 1.5,
            }}
          >
            <Typography
              sx={{ typography: "s2", mb: cantStartReason ? 0.75 : 0 }}
            >
              <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
                {COPY.heldBackTitle(fallbackHeldBackCount)}
              </Box>
              <Box component="span" sx={{ color: "text.secondary" }}>
                {` · ${LIVE_RUN_PLAN_COPY.heldBackSubtitle}`}
              </Box>
            </Typography>
            {cantStartReason && (
              <Stack direction="row" spacing={1} alignItems="center">
                <StatusBadge
                  status={READINESS_LINE_STATUS.BLOCKED}
                  role={
                    READINESS_LINE_STATUS_ROLE[READINESS_LINE_STATUS.BLOCKED]
                  }
                  label=""
                  variant="dot"
                  sx={{ gap: 0, flexShrink: 0 }}
                />
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.primary",
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {cantStartReason}
                </Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    flexShrink: 0,
                  }}
                >
                  {LIVE_RUN_PLAN_COPY.heldBackScenariosCount(
                    fallbackHeldBackCount,
                  )}
                </Typography>
              </Stack>
            )}
          </Box>
        )}
        {selection &&
          !blocked &&
          !showCantStartSummary &&
          Number.isInteger(selection.running) && (
            <Typography
              data-testid="run-will-run"
              sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
            >
              {COPY.willRun(selection.running, selection.requested)}
            </Typography>
          )}
        {showIntegratedReadiness && (
          <ReadyToRunSection
            envId={env?.id}
            picks={picks}
            keys={selectionKeys}
            trials={effectiveTrials}
            readiness={readiness}
            view={readyView}
            onSendingChange={setSendingCheck}
            onOpenAgentVersions={
              onOpenAgentVersions &&
              (() => {
                onOpenAgentVersions();
                close();
              })
            }
            onGoToChat={onGoToChat}
            planBlockers={liveViewEnabled ? planBlockers : []}
            planReadinessLines={liveViewEnabled ? planReadinessLines : []}
            canEdit={canEdit}
            disabled={submitting}
            onAfterBlockerSave={async () => {
              await Promise.all([plan.refetch?.(), readiness.refetch?.()]);
            }}
            onAfterRecheck={() => {
              plan.refetch?.();
            }}
          />
        )}
        {liveViewEnabled && hasPlanChecks && !showIntegratedReadiness && (
          <RunPlanChecksSection
            envId={env?.id}
            picks={picks}
            readinessLines={planReadinessLines}
            blockers={planBlockers}
            rechecking={Boolean(plan.isFetching)}
            disabled={submitting}
            canEdit={canEdit}
            onSendingChange={setSendingCheck}
            onAfterRecheck={() => {
              plan.refetch?.();
              if (versioned) readiness.refetch?.();
            }}
            onAfterSave={async () => {
              await Promise.all([
                plan.refetch?.(),
                versioned ? readiness.refetch?.() : Promise.resolve(),
              ]);
            }}
            onOpenAgentVersions={
              onOpenAgentVersions &&
              (() => {
                onOpenAgentVersions();
                close();
              })
            }
          />
        )}
        {liveViewEnabled &&
          conversationsCount != null &&
          runnableScenarioCount != null && (
            <Stack
              direction="row"
              spacing={1.5}
              alignItems="center"
              data-testid="run-plan-conversations"
            >
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  width: 96,
                  flexShrink: 0,
                }}
              >
                {LIVE_RUN_PLAN_COPY.conversationsLabel}
              </Typography>
              <Typography sx={{ typography: "s2", color: "text.primary" }}>
                {LIVE_RUN_PLAN_COPY.conversationsFormula(
                  trials,
                  runnableScenarioCount,
                  conversationsCount,
                )}
              </Typography>
            </Stack>
          )}
        {liveViewEnabled && executionLimitsText && (
          <Stack
            direction="row"
            spacing={1.5}
            alignItems="center"
            data-testid="run-plan-limits"
          >
            <Typography
              sx={{
                typography: "s3",
                color: "text.secondary",
                width: 96,
                flexShrink: 0,
              }}
            >
              {LIVE_RUN_PLAN_COPY.limitsLabel}
            </Typography>
            <Typography sx={{ typography: "s2", color: "text.primary" }}>
              {executionLimitsText}
            </Typography>
          </Stack>
        )}
        {!topHeldBackBox && (
          <HeldBackBox
            shownRows={readyView?.open.map((item) => item.rowId)}
            selection={selection}
          />
        )}
        <ChangedSinceProvedBox warnings={changed} />
        <RunSeedLine
          seed={seed}
          value={seedValue}
          error={seedError}
          onChange={(next) => {
            setSeed(next);
            setDismissedError(error);
          }}
        />
        {drafts?.any && !(fixOffered && fixActive) && (
          <RunPlanNote
            data-testid="run-drafts-note"
            action={
              fixOffered && onReviewChanges && !drafts.stale ? (
                <Button size="small" onClick={onReviewChanges}>
                  {RUN_PLAN_COPY.reviewChanges}
                </Button>
              ) : null
            }
          >
            {draftsNote()}
          </RunPlanNote>
        )}
        {blockedToolLines}
        {blocked && (
          <Typography sx={STOP_SX} data-testid="run-blocked">
            {blocked}
          </Typography>
        )}
        {members.isError && !members.data && (
          <Typography sx={STOP_SX}>{COPY.membersError}</Typography>
        )}
        {missing.length > 0 && !blocked && (
          <RunPlanNote severity="warning">
            {COPY.notInSuite(missing, named(suite))}
          </RunPlanNote>
        )}
        {/* Kept rendered while empty so the live region is announced. */}
        <Stack
          spacing={1}
          aria-live="polite"
          data-testid="run-plan"
          sx={{ "&:empty": { mt: 0 } }}
        >
          {plan.isLoading && (
            <Box role="progressbar" aria-busy="true" aria-label={COPY.checking}>
              <Skeleton variant="rounded" height={32} />
            </Box>
          )}
          {planFailed && (
            <RunPlanNote
              severity="warning"
              data-testid="run-plan-failed"
              action={
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => plan.refetch()}
                >
                  {COPY.retryPlan}
                </Button>
              }
            >
              {COPY.planError}
            </RunPlanNote>
          )}
          {warnings.map((warning) => (
            <RunPlanNote
              key={`${warning.code}:${warning.piece || ""}`}
              severity="warning"
              data-testid="run-warning"
            >
              {warning.message}
            </RunPlanNote>
          ))}
        </Stack>
      </>
    );
  };

  const environment = options.environment.find(
    (one) => one.id === selected.environment,
  );

  const submitBanner =
    liveViewEnabled && (notCreatedError || isSubmitUnconfirmed) ? (
      <RunSubmitOutcomeBanner
        notCreatedError={notCreatedError}
        unconfirmedSubmission={isSubmitUnconfirmed ? submitOutcome : null}
        findingSubmittedRun={findingSubmittedRun}
        findSubmittedRunError={findSubmittedRunError}
        onFindSubmittedRun={onFindSubmittedRun}
        onOpenRunsTab={onOpenRunsTab}
      />
    ) : null;

  return (
    <RunPlanDrawer
      open={open}
      request={request}
      title={
        liveViewEnabled && runnableScenarioCount != null
          ? COPY.runCount(runnableScenarioCount)
          : undefined
      }
      subtitle={RUN_PLAN_COPY.subtitle(
        env?.name,
        environment && named(environment),
      )}
      banner={submitBanner}
      busy={fixActive}
      locked={submitting}
      collapsed={collapsed}
      onCollapsedChange={onCollapsedChange}
      overBeside={overBeside}
      onClose={onClose}
      footer={(close) => (
        <>
          <Button color="inherit" onClick={close} disabled={submitting}>
            {COPY.cancel}
          </Button>
          <CustomTooltip
            show={pairChecking}
            size="small"
            arrow
            title={READY_TO_RUN_COPY.states.checking}
          >
            <span>
              <Button
                variant="contained"
                onClick={submit}
                disabled={!canSubmit}
                startIcon={<Iconify icon="solar:play-bold" width={16} />}
              >
                {runLabel}
              </Button>
            </span>
          </CustomTooltip>
        </>
      )}
    >
      {(close) => (
        <>
          {body(close)}
          {dialogError && (
            <Typography role="alert" sx={STOP_SX} data-testid="run-error">
              {errorText}
            </Typography>
          )}
        </>
      )}
    </RunPlanDrawer>
  );
}

RunDialog.propTypes = {
  open: PropTypes.bool,
  env: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    agentType: PropTypes.string,
    endConditions: PropTypes.shape({
      max_duration_seconds: PropTypes.number,
      max_turns: PropTypes.number,
    }),
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    benchmarkRelease: PropTypes.shape({
      isLocked: PropTypes.bool,
      testOnly: PropTypes.bool,
      repeats: PropTypes.number,
    }),
  }),
  // Undefined runs every scenario.
  scenarioIds: PropTypes.arrayOf(PropTypes.string),
  trials: PropTypes.number,
  // {agent, environment, suite} → version id and the split ("train" or
  // "test"), pre-selected (a re-run's versions and split).
  initialPicks: PropTypes.objectOf(PropTypes.string),
  initialSeed: PropTypes.string,
  onClose: PropTypes.func,
  // Opens the agent's versions for a fix made on the agent; absent where that can't open.
  onOpenAgentVersions: PropTypes.func,
  // Only where the page has no builder chat: takes the user to it.
  onGoToChat: PropTypes.func,
  // Opens the review of the unsaved changes; absent where that can't open.
  onReviewChanges: PropTypes.func,
  // (picks, scenarioIds, resolved version ids, seed or null, split or null)
  onSubmit: PropTypes.func,
  submitting: PropTypes.bool,
  error: PropTypes.object,
  submitOutcome: PropTypes.shape({
    code: PropTypes.string,
    idempotencyKey: PropTypes.string,
  }),
  onFindSubmittedRun: PropTypes.func,
  findingSubmittedRun: PropTypes.bool,
  findSubmittedRunError: PropTypes.object,
  onOpenRunsTab: PropTypes.func,
  canEdit: PropTypes.bool,
  liveViewEnabled: PropTypes.bool,
  executionLimits: PropTypes.shape({
    callTimeoutSeconds: PropTypes.number,
    maxTurns: PropTypes.number,
    jobMaxDurationSeconds: PropTypes.number,
  }),
  // Only the edge tab shows; the body stays mounted.
  // Changes each time the run plan is asked for.
  request: PropTypes.number,
  collapsed: PropTypes.bool,
  onCollapsedChange: PropTypes.func,
  overBeside: PropTypes.bool,
};
