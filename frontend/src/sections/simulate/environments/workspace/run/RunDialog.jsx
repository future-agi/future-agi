import PropTypes from "prop-types";
import { useContext, useEffect, useMemo, useRef, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { Box, Button, Link, Skeleton, Stack, Typography } from "@mui/material";
import { useDebounce } from "src/hooks/use-debounce";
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
  useSuiteMembersPage,
} from "src/api/simulate-environments/versions";
import { useGetPersonasPaginated } from "src/api/persona/persona";
import {
  useReadiness,
  useRereadWhenDefaultsMove,
} from "src/api/simulate-environments/readiness";
import {
  fixIsActive,
  useFixRun,
} from "src/api/simulate-environments/readinessFix";
import {
  creditLimitInputValue,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import { DRAFTS_COPY, RUN_DIALOG_COPY as COPY } from "../workspace.constants";
import {
  inlineRunError,
  isRunNotCreatedError,
  planRefusal,
  runLimitRefusal,
  seedRefusal,
} from "./runErrors";
import {
  LIVE_RUN_PLAN_COPY,
  READINESS_LINE_STATUS,
  READINESS_LINE_STATUS_ROLE,
  RUN_SUBMIT_OUTCOME,
  formatExecutionLimits,
} from "./liveRunPlan.constants";
import PlanFactRows from "./PlanFactRows";
import ScenarioChecklist from "./ScenarioChecklist";
import { PlanRowSkeleton } from "./PlanRow";
import { SplitRow, TrialsRow, VersionPickerRow } from "./PlanPickerRows";
import RunPlanChecksSection from "./RunPlanChecksSection";
import RunSubmitOutcomeBanner from "./RunSubmitOutcomeBanner";
import RunBlockedLine from "./RunBlockedLine";
import RunCostSection from "./RunCostSection";
import { validateRunMaxCredits } from "./runCostValidation";
import RunPlanDrawer from "./RunPlanDrawer";
import RunPlanNote from "./RunPlanNote";
import {
  TRIALS_COPY,
  runsProblem,
  useMaxRuns,
} from "../scenarios/trialsLimits";
import useRunPick, { KEYS_SETTLE_MS, MAX_LEFT_OUT } from "./useRunPick";
import { named } from "../agents/agentVersionStatus";
import HeldBackBox from "./HeldBackBox";
import ReadyToRunSection from "./readiness/ReadyToRunSection";
import SwitchPrompt from "./readiness/SwitchPrompt";
import {
  READY_TO_RUN_COPY,
  RUN_PLAN_COPY,
} from "./readiness/readiness.constants";
import { readinessView } from "./readiness/readinessView";

// The run plan's warning that saved changes moved what some scenarios are graded on since they were proved.
const CHANGED_SINCE_PROVED = "scenarios_need_revalidation";

// Offered: active versions, agent versions whose check passed, and always the default.
const PICKABLE = VERSION_PIECES;
const ROW_ORDER = ["agent", "environment", "suite"];
const LIVE_SX = { transition: "opacity 150ms", "&:empty": { display: "none" } };
const DIMMED_SX = { ...LIVE_SX, opacity: 0.5 };
// An older release-backed environment or scenario version, which no run plays, is marked
// unpickable by the server and isn't offered.
const offered = (piece, version) =>
  version.isDefault ||
  (piece === "agent"
    ? version.pickable
    : version.status === "active" && version.pickable !== false);

const STOP_SX = { typography: "s3", color: "error.main" };

/**
 * Pick the agent, environment and scenario versions a run uses, see what to
 * watch out for, and start it with the versions shown here. While the server
 * offers Fix, what isn't ready can be sent to the builder chat from here. When
 * the picked pair is locked, the run can take its train or test split.
 */
function SavedPersonasLoader({ channel, enabled, onLoaded }) {
  const { data } = useGetPersonasPaginated({
    page: 1,
    pageSize: 100,
    simulationType: channel,
    enabled,
  });
  const results = data?.results;
  useEffect(() => {
    if (results) onLoaded(results);
  }, [results, onLoaded]);
  return null;
}
SavedPersonasLoader.propTypes = {
  channel: PropTypes.string,
  enabled: PropTypes.bool,
  onLoaded: PropTypes.func.isRequired,
};

export default function RunDialog({
  open,
  env,
  scenarioIds,
  excludeIds,
  unscorableKeys = [],
  trials = 1,
  onTrialsChange,
  onScenarioIdsChange,
  evaluations,
  suggestedEvaluations,
  onViewWorkers,
  initialPicks,
  initialSeed = null,
  initialMaxCredits = null,
  initialPersonaId = null,
  initialPersonaName = null,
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
  const versioned = Boolean(env?.versioning?.enabled);
  const versions = useEnvironmentVersions(env?.id, {
    enabled: open && versioned,
  });
  const { data } = versions;
  // Sealed release compositions have their own run plan; authored readiness
  // requires draft/default pointers that these environments intentionally lack.
  const authored = versioned && !env?.composition;
  const lookupFailed = versioned && versions.isError;
  const versionsReady =
    !versioned || (!versions.isLoading && Boolean(data) && !lookupFailed);
  const { data: drafts } = useDrafts(env?.id, {
    enabled: open && authored,
  });
  const maxRuns = useMaxRuns();
  const [personaId, setPersonaId] = useState(initialPersonaId || "");
  useEffect(() => {
    setPersonaId(initialPersonaId || "");
  }, [initialPersonaId]);
  const envPersonaChannel =
    env?.agentType === "voice" ? "voice" : env?.agentType ? "text" : null;
  const hasQueryClient = Boolean(useContext(QueryClientContext));
  const [savedPersonas, setSavedPersonas] = useState([]);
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
  // A re-run's versions: "checking" until their plan resolves, "fellBack" to the defaults when they can't run now.
  // With versioning off there are none to check, though the run may carry the ones it had.
  const [rerun, setRerun] = useState(() =>
    versioned && PICKABLE.some((piece) => initialPicks?.[piece])
      ? "checking"
      : "done",
  );
  // Only the re-run's agent version fell back; its other versions are kept.
  const [agentFellBack, setAgentFellBack] = useState(false);
  const [dismissedError, setDismissedError] = useState(null);
  // Empty keeps the environment's seed; sent as typed so the server validates it.
  const [seed, setSeed] = useState(() => initialSeed ?? "");
  const seedValue = seed.trim() || null;
  // Per-run credit limit at list rates; seeded from initialMaxCredits or the workspace max.
  // A run's saved limit can arrive as decimal text ("100.00"); it reads as 100.
  const initialLimit = parseCredits(initialMaxCredits);
  const [maxCreditsInput, setMaxCreditsInput] = useState(() =>
    creditLimitInputValue(initialLimit),
  );
  const [maxCreditsTouched, setMaxCreditsTouched] = useState(
    () => initialLimit != null,
  );
  // Per piece, the fix's saved version whose switch prompt was turned down.
  const [kept, setKept] = useState({});
  // The Ready to run line Held back's Fix asked for; a new object each ask, so the same line opens again.
  const [focus, setFocus] = useState(null);
  const [trialsProblem, setTrialsProblem] = useState(null);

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
  // Agent versions a run can't take yet stay listed, greyed, with why, so none looks missing.
  const unoffered = useMemo(
    () =>
      (data?.agent || []).filter(
        (version) =>
          !offered("agent", version) && version.status !== "discarded",
      ),
    [data],
  );
  const defaultId = (piece) => data?.defaults?.[piece]?.id || null;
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
  const lockedVersion = currentLockedVersion(
    data?.lockedVersions,
    selected.environment,
    selected.suite,
  );
  const runSplit = lockedVersion ? split : null;
  const suiteTotal = suite?.scenarioCount ?? null;
  // A split's scenarios, from its whole-split plan, which readiness reads by name.
  const splitPlan = useRunPlan(env?.id, picks, {
    enabled: open && versionsReady && Boolean(runSplit),
    split: runSplit,
  });
  const splitKeys = runSplit ? splitPlan.data?.scenario_keys ?? null : null;
  // The list to tick, read a page at a time and searched on the server; a split lists only its own.
  const [search, setSearch] = useState("");
  const searched = useDebounce(search.trim(), KEYS_SETTLE_MS);
  const members = useSuiteMembersPage(env?.id, selected.suite, {
    search: searched,
    split: runSplit,
    picks,
    enabled: open && versioned && Boolean(selected.suite),
  });
  const listed = useMemo(
    () => members.data?.pages.flatMap((page) => page.items || []),
    [members.data],
  );
  const listedTotal = members.data?.pages[0]?.total ?? null;
  const membersStatus =
    members.error?.statusCode ?? members.error?.response?.status;
  const membersRefused = membersStatus >= 400 && membersStatus < 500;
  // This scenario version's unsearched list has loaded, not the last version's kept on screen.
  const listSettled =
    Boolean(listed) && !members.isPlaceholderData && !searched && !runSplit;
  // Every key of the version, once its whole list has loaded.
  const everyKey =
    listSettled && !members.hasNextPage && listed.length === suiteTotal
      ? listed.map((one) => one.scenario_key)
      : null;
  const scenarioPick = useRunPick({
    scenarioIds,
    excludeIds,
    onChange: onScenarioIdsChange,
    suiteId: selected.suite,
    suiteTotal,
    split: runSplit,
    splitKeys,
    everyKey,
    listSettled,
    nameAll: Boolean(picks.suite),
  });
  const { current, runAll, runIds, leftOut, pickedCount, askKeys, askLeftOut } =
    scenarioPick;
  // Run-all names no scenarios: the server runs the picked saved suite whole, or its split.
  const needsMembers =
    runAll &&
    !runSplit &&
    Boolean(picks.suite || (env?.versioning?.enabled && selected.suite));
  const splitFailed = Boolean(runSplit) && splitPlan.isError;
  const checklist =
    versioned &&
    Boolean(selected.suite) &&
    // A failed search keeps the list and its search box, so the search can change.
    !(members.isError && !members.data && !searched) &&
    !splitFailed;
  // A split is asked about once its own scenarios are known; a failed read of them says why on its own.
  const splitSettled = !runSplit || Boolean(splitKeys);

  // No keys reads as the whole suite on the server, so an empty selection asks for no plan.
  const planWanted = runAll || runIds?.length > 0 || leftOut !== undefined;
  const plan = useRunPlan(env?.id, picks, {
    enabled:
      open &&
      versionsReady &&
      planWanted &&
      splitSettled &&
      !scenarioPick.refused,
    scenarioKeys: askKeys,
    excludeKeys: askLeftOut,
    split: runSplit,
    trials: effectiveTrials,
    keepPrevious: true,
  });
  const planCost = plan.data?.cost ?? null;
  const planMaxAllowed = parseCredits(planCost?.max_allowed);
  useEffect(() => {
    if (maxCreditsTouched || !planCost || planCost.reason === "billing_off") {
      return;
    }
    if (planMaxAllowed != null) {
      setMaxCreditsInput(creditLimitInputValue(planMaxAllowed));
    }
  }, [maxCreditsTouched, planCost, planMaxAllowed]);
  useEffect(() => {
    if (
      initialLimit != null &&
      planMaxAllowed != null &&
      initialLimit > planMaxAllowed &&
      maxCreditsInput === creditLimitInputValue(initialLimit)
    ) {
      setMaxCreditsInput(creditLimitInputValue(planMaxAllowed));
    }
  }, [initialLimit, planMaxAllowed, maxCreditsInput]);
  const allWarnings = plan.data?.warnings || [];
  const changed = allWarnings.filter(
    (one) => one.code === CHANGED_SINCE_PROVED,
  );
  const warnings = allWarnings.filter(
    (one) => one.code !== CHANGED_SINCE_PROVED,
  );
  // What readiness holds back for these picks and scenarios, and how many run; a whole split, its scenarios.
  const selectionKeys = askKeys ?? (runSplit ? splitKeys : null);
  // A selection is asked about only once settled and with at least one picked, else the server refuses the keys.
  const selectionSettled =
    splitSettled && (selectionKeys === null || selectionKeys.length > 0);
  const readiness = useReadiness(env?.id, picks, {
    keys: selectionKeys,
    exclude: askLeftOut,
    trials: effectiveTrials,
    enabled:
      open &&
      authored &&
      versionsReady &&
      selectionSettled &&
      !scenarioPick.refused,
    keepPrevious: true,
  });
  // The last answers stay on screen, dimmed, until the new pick's land; Run waits for them.
  const refreshing =
    scenarioPick.pending ||
    readiness.isPlaceholderData ||
    plan.isPlaceholderData;
  const selection = selectionSettled
    ? env?.composition
      ? plan.data?.selection
      : readiness.data?.selection
    : null;
  const readyView = useMemo(
    () => (readiness.data ? readinessView(readiness.data) : null),
    [readiness.data],
  );
  useRereadWhenDefaultsMove(env?.id, data?.defaults);
  // A held-back row's Fix opens the Ready to run line of its area, when that line is shown.
  const areaOf = useMemo(() => {
    const shown = new Set(readyView?.open.map((line) => line.area));
    const byRow = new Map(
      (readiness.data?.areas || []).flatMap((area) =>
        (area.rows || []).map((rowId) => [rowId, area.id]),
      ),
    );
    return (rowId) => (shown.has(byRow.get(rowId)) ? byRow.get(rowId) : null);
  }, [readiness.data, readyView]);
  const fixHeld = (area) => setFocus({ area });
  const fixOffered = Boolean(readyView?.groups);
  const fixRun =
    useFixRun(env?.id, { enabled: open && fixOffered }).data ?? null;
  const fixActive = fixIsActive(fixRun);
  // From a Re-check click until the server says it is checking, Run waits too.
  const [sendingCheck, setSendingCheck] = useState(false);
  const refusedPlan =
    planRefusal(plan.error) ||
    (splitFailed ? planRefusal(splitPlan.error) : null);
  const unknownPicks =
    readiness.error?.error === "scenario_selection_unknown"
      ? readiness.error.message
      : null;
  const planFailed =
    plan.isError &&
    !plan.data &&
    !refusedPlan &&
    !splitFailed &&
    !isVersioningDisabled(plan.error);

  useEffect(() => {
    if (rerun !== "checking" || !data || !versionsReady) return;
    const stale = PICKABLE.filter(
      (piece) =>
        overrides[piece] &&
        !options[piece].some((one) => one.id === overrides[piece]),
    );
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
    } else if (plan.data || plan.isError || !planWanted) {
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
    planWanted,
  ]);

  let blocked = null;
  if (runAll && runSplit && lockedVersion[runSplit] === 0) {
    blocked = COPY.split.empty(runSplit);
  } else if (needsMembers && suiteTotal === 0) {
    blocked = COPY.emptySuite(named(suite));
  } else if (!runAll && pickedCount === 0) {
    blocked = RUN_PLAN_COPY.noneSelected;
  } else if (scenarioPick.tooManyLeftOut) {
    blocked = COPY.tooManyLeftOut(MAX_LEFT_OUT);
  }
  // The server caps calls per run; a whole-suite run leaves out what nothing can score, as the workspace sends it.
  const dropped =
    !runIds && !runSplit
      ? unscorableKeys.filter((key) => !leftOut?.includes(key)).length
      : 0;
  if (!blocked && pickedCount)
    blocked = runsProblem(
      selection?.running ?? Math.max(0, pickedCount - dropped),
      effectiveTrials,
      maxRuns,
    );
  // The server counts the calls (scenarios × trials) and names the cap.
  const {
    calls,
    max_executions: maxCalls,
    trials: planTrials,
  } = plan.data ?? {};
  if (!blocked && calls != null && maxCalls != null && calls > maxCalls)
    blocked = TRIALS_COPY.tooManyRuns(calls / planTrials, planTrials, maxCalls);
  const planReadinessLines = liveViewEnabled
    ? plan.data?.readiness_lines || []
    : [];
  const planBlockers = liveViewEnabled ? plan.data?.blockers || [] : [];
  const hasPlanBlockers = planBlockers.length > 0;
  const hasPlanChecks =
    planReadinessLines.length > 0 || planBlockers.length > 0;
  // Tools that reach production or readiness checks that hold back every selected case.
  const blockedTools = plan.data ? plan.data.blocked_tools : [];
  const RUNNER_PREREQ_CODES = new Set([
    "public_base_url_missing",
    "public_base_url_invalid",
    "sandbox_sdk_missing",
    "sandbox_provider_not_configured",
    "simulator_model_not_configured",
  ]);
  const runnerWarnings = (plan.data?.warnings || []).filter((entry) =>
    RUNNER_PREREQ_CODES.has(entry?.code),
  );
  const runnerDocsPath = runnerWarnings.find(
    (entry) => entry?.details?.docs_path,
  )?.details?.docs_path;
  if (
    !blocked &&
    plan.data &&
    !plan.data.runnable &&
    (!liveViewEnabled || blockedTools.length > 0 || !hasPlanBlockers)
  ) {
    blocked =
      runnerWarnings.length > 0
        ? runnerWarnings.map((entry) => entry.message).join(" ")
        : plan.data.blocked_code === "all_cases_blocked"
          ? COPY.allHeld
          : COPY.allBlocked(blockedTools.map((entry) => entry.tool));
  }
  // With `next` set, a run of unproved cases starts their check or runs them unvalidated, so it isn't held.
  const hasNextStep = Boolean(
    selection?.next && READY_TO_RUN_COPY.nextVerdict[selection.next],
  );
  if (
    !blocked &&
    selection?.held_back?.count > 0 &&
    selection.running === 0 &&
    !hasNextStep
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
  const limitServerError = submitError ? runLimitRefusal(submitError) : null;
  const voice = env?.agentType != null ? env.agentType === "voice" : undefined;
  const maxCreditsValidation = validateRunMaxCredits(
    maxCreditsInput,
    planCost,
    voice,
  );
  const shownError =
    (seedError || limitServerError ? null : submitError) ||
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
    } else if (!runAll && Number.isInteger(pickedCount)) {
      runnableScenarioCount = Math.max(
        0,
        pickedCount - (plan.data?.held_back ?? 0),
      );
    } else if (runAll && runSplit && Array.isArray(splitKeys)) {
      runnableScenarioCount = Math.max(
        0,
        splitKeys.length - (plan.data?.held_back ?? 0),
      );
    } else if (Number.isInteger(suiteTotal)) {
      runnableScenarioCount = Math.max(
        0,
        suiteTotal - (plan.data?.held_back ?? 0),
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
    !refreshing &&
    versionsReady &&
    rerun === "done" &&
    (Boolean(plan.data) || planFailed) &&
    !refusedPlan &&
    !splitFailed &&
    !blocked &&
    !hasPlanBlockers &&
    !isSubmitUnconfirmed &&
    (!liveViewEnabled || runnableScenarioCount !== 0) &&
    !seedError &&
    !maxCreditsValidation.error &&
    !trialsProblem &&
    // The server refuses a run while the pair is checked or after its check failed; the section says which.
    !readyView?.holdsRun &&
    !sendingCheck &&
    !unknownPicks &&
    (!needsMembers || suiteTotal !== 0);

  // With readiness, the button says how many run; held ones are never sent, so nothing reads "anyway".
  // Never offer "Run anyway" when blocked (e.g. 0 scenarios selected) or running 0 scenarios.
  const hasRunnableWarnings =
    warnings.length > 0 &&
    !blocked &&
    pickedCount !== 0 &&
    selection?.running !== 0;
  let runLabel = hasRunnableWarnings ? COPY.runAnyway : COPY.run;
  if (selection?.running > 0) runLabel = COPY.runCount(selection.running);
  if (liveViewEnabled && runnableScenarioCount != null) {
    runLabel = COPY.runCount(runnableScenarioCount);
  }
  // Run waits on a read or a check in flight; it says so instead of greying out unexplained.
  const waiting =
    refreshing ||
    sendingCheck ||
    !versionsReady ||
    rerun === "checking" ||
    (!plan.data && !planFailed && !refusedPlan);
  if (waiting && !blocked && !splitFailed) runLabel = RUN_PLAN_COPY.waiting;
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
    // Until the environment and suite defaults exist, send only the user's explicit picks. A release-backed default
    // is never pinned (the server refuses it); unlike an agent version, only an explicit `pickable: false` rules one out.
    const pinnable = (version) =>
      Boolean(version) && version.pickable !== false;
    const canPinRuns =
      pinnable(data?.defaults?.environment) && pinnable(data?.defaults?.suite);
    const submitted = [
      picks,
      env?.composition ? plan.data?.scenario_keys ?? runIds : runIds,
      canPinRuns ? selected : picks,
      seedValue,
      runSplit,
      leftOut,
    ];
    const chosenPersonaId = personaId || null;
    if (chosenPersonaId != null) {
      submitted.push(
        benchmarkLockedRepeats != null ? effectiveTrials : undefined,
        maxCreditsValidation.value,
        chosenPersonaId,
      );
    } else if (maxCreditsValidation.value != null) {
      submitted.push(
        benchmarkLockedRepeats != null ? effectiveTrials : undefined,
        maxCreditsValidation.value,
      );
    } else if (benchmarkLockedRepeats != null) {
      // A benchmark release's locked repeats override the trials the run plan holds.
      submitted.push(effectiveTrials);
    }
    onSubmit?.(...submitted);
  };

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
  const splitDropped =
    Boolean(initialPicks?.split) &&
    !splitTouched &&
    rerun !== "checking" &&
    Boolean(data) &&
    !runSplit;

  // A whole split names its lock and how many run; a pick of its scenarios shows in the list instead.
  const splitLine = runAll && runSplit && !blocked && (
    <Typography sx={{ typography: "s3", color: "text.secondary" }}>
      {COPY.split.line(
        runSplit,
        splitKeys?.length ?? lockedVersion[runSplit],
        lockedVersion.label,
      )}
    </Typography>
  );
  const agentName = env?.testSubject?.name;

  // How many scenarios the trials multiply: the server's count once readiness has one, else the picked keys.
  const scenarioCount = Number.isInteger(selection?.running)
    ? selection.running
    : pickedCount;
  const effectiveScenarioCount =
    scenarioCount != null
      ? scenarioCount
      : !runAll && runIds
        ? runIds.length
        : runSplit && (splitKeys?.length ?? lockedVersion?.[runSplit])
          ? splitKeys?.length ?? lockedVersion[runSplit]
          : listed?.length || null;
  const totalCalls =
    effectiveScenarioCount != null && effectiveScenarioCount > 0
      ? effectiveScenarioCount * effectiveTrials
      : null;
  const scenarioLine = () => {
    const repeats =
      effectiveTrials > 1 ? ` ${COPY.trials(effectiveTrials)}` : "";
    const lockNote = benchmarkLockedRepeats
      ? ` · ${COPY.trialsLockedByBenchmark}`
      : "";
    if (blocked) return null;
    const selectedTotal = !runAll
      ? pickedCount
      : runSplit
        ? splitKeys?.length ?? lockedVersion[runSplit]
        : suiteTotal ?? null;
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
      if (pickedCount == null) return null;
      const line = describesSelectionOnly
        ? LIVE_RUN_PLAN_COPY.selectedScenarios(pickedCount)
        : COPY.selectedScenarios(pickedCount);
      return `${line}${repeats}${lockNote}`;
    }
    if (runSplit) return null;
    if (!selected.suite) return null;
    if (!needsMembers) {
      const line = describesSelectionOnly
        ? LIVE_RUN_PLAN_COPY.selectedAllCurrentScenarios(named(suite))
        : COPY.allCurrentScenarios(named(suite));
      return `${line}${repeats}${lockNote}`;
    }
    if (suiteTotal == null) return null;
    const line = describesSelectionOnly
      ? LIVE_RUN_PLAN_COPY.selectedAllScenarios(suiteTotal, named(suite))
      : COPY.allScenarios(suiteTotal, named(suite));
    return `${line}${repeats}${lockNote}`;
  };

  // The held-back box names every reason, the blocked tools' among them.
  const showIntegratedReadiness =
    authored &&
    !isVersioningDisabled(readiness.error) &&
    (Boolean(readyView) ||
      readiness.isLoading ||
      (readiness.isError && (!liveViewEnabled || !hasPlanChecks)));
  // With live view off the readiness row mounts whenever the run is authored, as before.
  const showReadySection = liveViewEnabled ? showIntegratedReadiness : authored;
  const blockedToolLines = plan.data && !selection?.held_back?.count && (
    <RunBlockedLine
      blockedTools={blockedTools}
      heldBack={plan.data.held_back}
    />
  );

  const selectedScenarioTotal = Number.isInteger(selection?.requested)
    ? selection.requested
    : !runAll && Number.isInteger(pickedCount)
      ? pickedCount
      : runAll && runSplit
        ? splitKeys?.length ?? lockedVersion?.[runSplit] ?? 0
        : Number.isInteger(suiteTotal)
          ? suiteTotal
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
  const fallbackHeldBackCount =
    showCantStartSummary && !(selection?.held_back?.count > 0)
      ? plan.data?.held_back > 0
        ? plan.data.held_back
        : selectedScenarioTotal
      : 0;
  const heldNotes = (selection?.held_back?.count > 0 || changed.length > 0) && (
    <Box sx={refreshing ? DIMMED_SX : LIVE_SX}>
      <HeldBackBox
        selection={selection}
        rows={readiness.data?.rows}
        areaOf={areaOf}
        changed={changed}
        onFix={fixHeld}
      />
    </Box>
  );
  // Held back for these versions: picked ones the server reported, by key, with why.
  const heldKeys = useMemo(() => {
    const held = selection?.held_back;
    const byKey = held?.by_key ?? {};
    const own = held?.reason_by_key ?? {};
    return Object.fromEntries(
      (held?.keys ?? []).map((key) => [
        key,
        own[key] ||
          COPY.heldCodes[byKey[key]] ||
          selection?.reasons?.[byKey[key]] ||
          "",
      ]),
    );
  }, [selection]);
  const firstHeldArea = Object.values(selection?.held_back?.by_key ?? {})
    .map(areaOf)
    .find(Boolean);

  const body = (close) => {
    if (versioned && versions.isLoading) {
      return (
        <Box role="progressbar" aria-busy="true" aria-label={COPY.loading}>
          {ROW_ORDER.map((piece) => (
            <PlanRowSkeleton
              key={piece}
              label={RUN_PLAN_COPY.pickers[piece]}
              width={120}
            />
          ))}
          <PlanRowSkeleton label={RUN_PLAN_COPY.trialsLabel} width={240} />
        </Box>
      );
    }
    if (lookupFailed) {
      return (
        <RunPlanNote
          severity="warning"
          action={
            <Button
              variant="outlined"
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
    if (versioned && !data) {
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
        <Box>
          {versioned &&
            ROW_ORDER.filter(
              (piece) =>
                piece !== "agent" || !env?.composition || options.agent.length,
            ).map((piece) => (
              <VersionPickerRow
                key={piece}
                piece={piece}
                agentName={agentName}
                value={selected[piece]}
                options={options[piece]}
                unoffered={piece === "agent" ? unoffered : []}
                disabled={submitting || rerun === "fellBack"}
                errorText={pickerError === piece ? errorText : null}
                onChange={(id) => pick(piece, id)}
              />
            ))}
          {lockedVersion && (
            <SplitRow
              lockedVersion={lockedVersion}
              testOnly={Boolean(env?.benchmarkRelease?.testOnly)}
              value={runSplit}
              line={splitLine}
              disabled={submitting}
              onChange={(next) => {
                setSplit(next);
                setSplitTouched(true);
                setDismissedError(error);
              }}
            />
          )}
          {showReadySection && (
            <ReadyToRunSection
              envId={env?.id}
              isBenchmark={Boolean(env?.benchmarkRelease)}
              picks={picks}
              keys={selectionKeys}
              exclude={askLeftOut}
              trials={effectiveTrials}
              readiness={readiness}
              view={readyView}
              selection={selection}
              stale={refreshing}
              nothingPicked={pickedCount === 0}
              focus={focus}
              notes={heldNotes}
              runHeld={
                Boolean(readyView?.holdsRun) ||
                hasPlanBlockers ||
                (selection?.running === 0 && !hasNextStep)
              }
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
          <TrialsRow
            onProblem={setTrialsProblem}
            trials={effectiveTrials}
            scenarioCount={scenarioCount}
            disabled={submitting}
            onChange={
              benchmarkLockedRepeats != null ? undefined : onTrialsChange
            }
            detail={
              benchmarkLockedRepeats != null && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {COPY.trialsLockedByBenchmark}
                </Typography>
              )
            }
          />
          <PlanFactRows
            env={env}
            evaluations={evaluations}
            suggestedEvaluations={suggestedEvaluations}
            onViewWorkers={onViewWorkers}
            persona={
              savedPersonas.length > 0 || Boolean(personaId)
                ? {
                    value: personaId,
                    options: savedPersonas,
                    fallbackName: initialPersonaName,
                    disabled: submitting,
                    onChange: (next) => {
                      setPersonaId(next);
                      setDismissedError(error);
                    },
                  }
                : undefined
            }
            seed={{
              seed,
              value: seedValue,
              error: seedError,
              onChange: (next) => {
                setSeed(next);
                setDismissedError(error);
              },
            }}
          />
        </Box>
        <RunCostSection
          cost={planCost}
          value={maxCreditsInput}
          onChange={(next) => {
            setMaxCreditsInput(next);
            setMaxCreditsTouched(true);
            setDismissedError(error);
          }}
          totalCalls={totalCalls}
          voice={voice}
          disabled={submitting}
          serverError={limitServerError}
        />
        {!showReadySection && heldNotes}
        {checklist && (
          <ScenarioChecklist
            members={listed}
            total={listedTotal}
            // The last answer stays (dimmed) while ticks are asked about; a pick the version lacks runs none.
            picked={
              unknownPicks
                ? 0
                : Number.isInteger(selection?.running) && pickedCount !== 0
                  ? Math.min(selection.running, pickedCount ?? Infinity)
                  : pickedCount
            }
            asked={
              runSplit
                ? pickedCount ?? listedTotal
                : suiteTotal > 0
                  ? suiteTotal
                  : pickedCount
            }
            allState={
              (runAll && "all") ||
              (current.keys.size || current.all ? "some" : "none")
            }
            query={search}
            onQueryChange={setSearch}
            hasMore={Boolean(members.hasNextPage) && !members.isError}
            loadingMore={members.isFetchingNextPage}
            onLoadMore={() => members.fetchNextPage()}
            loading={members.isLoading}
            isPicked={scenarioPick.isPicked}
            heldBack={heldKeys}
            blockedTools={blockedTools}
            runRefused={Boolean(plan.data) && !plan.data.runnable}
            envLabel={environment && named(environment)}
            disabled={submitting}
            locked={Boolean(runSplit)}
            onToggle={scenarioPick.tick}
            onAll={scenarioPick.pickAll}
            onFixHeld={firstHeldArea ? () => fixHeld(firstHeldArea) : null}
          />
        )}
        {checklist && runSplit && (
          <RunPlanNote data-testid="run-split-picks">
            {COPY.split.locked(runSplit, scenarioPick.setAside)}
          </RunPlanNote>
        )}
        {switchTargets.map(({ piece, saved }) => (
          <SwitchPrompt
            key={piece}
            envId={env.id}
            piece={piece}
            picks={picks}
            saved={saved}
            // Another suite may hold scenarios this one lacks.
            keys={piece === "suite" ? scenarioIds ?? null : selectionKeys}
            exclude={piece === "suite" ? null : askLeftOut}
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
              <Button variant="outlined"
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
          <RunPlanNote data-testid="rerun-split-fallback">
            {COPY.split.rerunFallback}
          </RunPlanNote>
        )}
        {line && !checklist && (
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
                {`${COPY.heldBackLabel} · ${fallbackHeldBackCount}`}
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
              if (authored) readiness.refetch?.();
            }}
            onAfterSave={async () => {
              await Promise.all([
                plan.refetch?.(),
                authored ? readiness.refetch?.() : Promise.resolve(),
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
                  effectiveTrials,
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
        {drafts?.any && !(fixOffered && fixActive) && (
          <RunPlanNote
            data-testid="run-drafts-note"
            action={
              fixOffered && onReviewChanges && !drafts.stale ? (
                <Button variant="outlined" size="small" onClick={onReviewChanges}>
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
            {runnerDocsPath && (
              <>
                {" "}
                <Link
                  href={`https://docs.futureagi.com${runnerDocsPath}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  underline="hover"
                  data-testid="run-blocked-docs-link"
                >
                  Setup documentation
                </Link>
              </>
            )}
          </Typography>
        )}
        {unknownPicks && (
          <RunPlanNote
            severity="warning"
            data-testid="run-unknown-picks"
            action={
              <Button
                size="small"
                color="inherit"
                onClick={() => scenarioPick.pickAll(true)}
              >
                {COPY.pickAll}
              </Button>
            }
          >
            {unknownPicks}
          </RunPlanNote>
        )}
        {members.isError && (
          <RunPlanNote
            severity="warning"
            data-testid="run-members-failed"
            action={
              // A refused read (4xx) fails the same way again; only a server failure is worth retrying.
              !membersRefused && (
                <Button variant="outlined"
                  size="small"
                  color="inherit"
                  onClick={() =>
                    members.data ? members.fetchNextPage() : members.refetch()
                  }
                >
                  {COPY.retryPlan}
                </Button>
              )
            }
          >
            {COPY.membersError}
          </RunPlanNote>
        )}
        {splitFailed && !planRefusal(splitPlan.error) && (
          <RunPlanNote
            severity="warning"
            data-testid="run-split-failed"
            action={
              <Button variant="outlined"
                size="small"
                color="inherit"
                onClick={() => splitPlan.refetch()}
              >
                {COPY.retryPlan}
              </Button>
            }
          >
            {COPY.split.loadError(runSplit)}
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
                <Button variant="outlined"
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
    <>
      {hasQueryClient ? (
        <SavedPersonasLoader
          channel={envPersonaChannel}
          enabled={Boolean(open && env?.id)}
          onLoaded={setSavedPersonas}
        />
      ) : null}
      <RunPlanDrawer
        open={open}
        request={request}
        heading={
          liveViewEnabled && runnableScenarioCount != null
            ? COPY.runCount(runnableScenarioCount)
            : selection?.running > 0
              ? COPY.runCount(selection.running)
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
            <Button
              variant="outlined"
              onClick={close}
              disabled={submitting}
              sx={{ color: "text.primary", borderColor: "divider" }}
            >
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
                  color="primary"
                  onClick={submit}
                  disabled={!canSubmit}
                  data-testid="run-submit"
                  startIcon={<Iconify icon="solar:play-bold" width={14} />}
                  sx={{ transition: "none" }}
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
    </>
  );
}

RunDialog.propTypes = {
  open: PropTypes.bool,
  env: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    composition: PropTypes.object,
    agentType: PropTypes.string,
    endConditions: PropTypes.shape({
      max_duration_seconds: PropTypes.number,
      max_turns: PropTypes.number,
    }),
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    // The agent the environment tests, named beside its version picker.
    testSubject: PropTypes.shape({ name: PropTypes.string }),
    benchmarkRelease: PropTypes.shape({
      isLocked: PropTypes.bool,
      testOnly: PropTypes.bool,
      repeats: PropTypes.number,
    }),
  }),
  // Undefined runs every scenario, less excludeIds.
  scenarioIds: PropTypes.arrayOf(PropTypes.string),
  // With scenarioIds undefined, the scenarios left out of the whole suite.
  excludeIds: PropTypes.arrayOf(PropTypes.string),
  // Scenarios nothing can score: a run of the whole suite leaves them out.
  unscorableKeys: PropTypes.arrayOf(PropTypes.string),
  trials: PropTypes.number,
  // (n) when the plan's Trials per scenario changes; without it the field is read only.
  onTrialsChange: PropTypes.func,
  // (keys, excluded) when the plan's own list changes which scenarios run, so the scenarios table can follow: keys
  // for only these, else undefined with the ones left out of the whole suite.
  onScenarioIdsChange: PropTypes.func,
  // Opens where the agent's workers are listed in full; absent where that can't open.
  onViewWorkers: PropTypes.func,
  // The environment's selected evaluations, shown as tags; more can be added.
  evaluations: PropTypes.arrayOf(PropTypes.shape({ name: PropTypes.string })),
  // The environment's suggested evaluations not added yet, offered as dashed tags to add.
  suggestedEvaluations: PropTypes.arrayOf(
    PropTypes.shape({ name: PropTypes.string }),
  ),
  // {agent, environment, suite} → version id and the split ("train" or "test"), pre-selected (a re-run's).
  initialPicks: PropTypes.objectOf(PropTypes.string),
  initialSeed: PropTypes.string,
  initialMaxCredits: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  initialPersonaId: PropTypes.string,
  initialPersonaName: PropTypes.string,
  onClose: PropTypes.func,
  // Opens the agent's versions for a fix made on the agent; absent where that can't open.
  onOpenAgentVersions: PropTypes.func,
  // Only where the page has no builder chat: takes the user to it.
  onGoToChat: PropTypes.func,
  // Opens the review of the unsaved changes; absent where that can't open.
  onReviewChanges: PropTypes.func,
  // (picks, scenarioIds, resolved version ids, seed or null, split or null, left-out ids or undefined)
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
