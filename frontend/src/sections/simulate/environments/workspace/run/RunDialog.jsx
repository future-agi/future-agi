import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useDebounce } from "src/hooks/use-debounce";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  VERSION_PIECES,
  isVersioningDisabled,
  currentLockedVersion,
  useDrafts,
  useEnvironmentVersions,
  useRunPlan,
  useSuiteMembersPage,
} from "src/api/simulate-environments/versions";
import {
  useReadiness,
  useRereadWhenDefaultsMove,
} from "src/api/simulate-environments/readiness";
import {
  fixIsActive,
  useFixRun,
} from "src/api/simulate-environments/readinessFix";
import {
  AGENT_VERSIONS_COPY,
  DRAFTS_COPY,
  RUN_DIALOG_COPY as COPY,
} from "../workspace.constants";
import { inlineRunError, planRefusal, seedRefusal } from "./runErrors";
import PlanFactRows from "./PlanFactRows";
import ScenarioChecklist from "./ScenarioChecklist";
import PlanRow, { PlanRowSkeleton } from "./PlanRow";
import RunBlockedLine from "./RunBlockedLine";
import RunPlanDrawer from "./RunPlanDrawer";
import RunPlanNote from "./RunPlanNote";
import { runsProblem } from "../scenarios/trialsLimits";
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

// Only versions a run can take are offered: an active environment or scenario
// version, an agent version the server marks pickable (its check passed), and
// always the default.
const PICKABLE = VERSION_PIECES;
// Who runs, where, then which scenarios.
const ROW_ORDER = ["agent", "environment", "suite"];
// The run API's limit on trials per scenario.
const MAX_TRIALS = 20;
// How long the scenario ticks rest before readiness and the plan are asked about them.
const KEYS_SETTLE_MS = 400;
const LIVE_SX = { transition: "opacity 150ms", "&:empty": { display: "none" } };
const DIMMED_SX = { ...LIVE_SX, opacity: 0.5 };
const offered = (piece, version) =>
  version.isDefault ||
  (piece === "agent" ? version.pickable : version.status === "active");

// The one red line, kept for what stops the run.
const STOP_SX = { typography: "s3", color: "error.main" };
const PICKER_SX = {
  minWidth: 120,
  "& .MuiInputBase-root": { typography: "s1" },
  "& .MuiInputBase-input": { py: 0.5 },
};
const SPLITS = ["train", "test"];
const ALL = "all";

// Why an agent version isn't offered: its check failed or still runs, else it can't be run yet.
const whyNotOffered = (version) =>
  ["failed", "pending"].includes(version.preflightStatus)
    ? AGENT_VERSIONS_COPY.preflight[version.preflightStatus]
    : RUN_PLAN_COPY.cantRunYet;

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
  excludeIds,
  trials = 1,
  onTrialsChange,
  onScenarioIdsChange,
  evaluations,
  onViewWorkers,
  initialPicks,
  initialSeed = null,
  onClose,
  onOpenAgentVersions,
  onGoToChat,
  onReviewChanges,
  onSubmit,
  submitting = false,
  error = null,
  request,
  collapsed = false,
  onCollapsedChange,
  overBeside = false,
}) {
  const versions = useEnvironmentVersions(env?.id, { enabled: open });
  const { data } = versions;
  const versioned = Boolean(env?.versioning?.enabled);
  const lookupFailed = versioned && versions.isError;
  const versionsReady =
    !versions.isLoading && (!versioned || (Boolean(data) && !lookupFailed));
  const { data: drafts } = useDrafts(env?.id, {
    enabled: open && Boolean(env?.versioning?.enabled),
  });
  const [overrides, setOverrides] = useState(() =>
    Object.fromEntries(
      PICKABLE.filter((piece) => initialPicks?.[piece]).map((piece) => [
        piece,
        initialPicks[piece],
      ]),
    ),
  );
  // The split the user wants; it applies only while the picked pair is locked.
  const [split, setSplit] = useState(() => initialPicks?.split || null);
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
  // The Ready to run line Held back's Fix asked for; a new object each ask, so the same line opens again.
  const [focus, setFocus] = useState(null);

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
  // The plan's own pick: every scenario but `keys` (all), or only `keys`; null follows the scenarios table's.
  const [chosen, setChosen] = useState(null);
  // Scenarios picked elsewhere (the scenarios table) replace the list's own ticks.
  const idsSig = scenarioIds
    ? `i:${scenarioIds.join("\n")}`
    : `x:${(excludeIds || []).join("\n")}`;
  useEffect(() => setChosen(null), [idsSig]);
  const fromTable = useMemo(
    () =>
      scenarioIds
        ? { all: false, keys: new Set(scenarioIds) }
        : { all: true, keys: new Set(excludeIds || []) },
    // idsSig stands for both lists.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [idsSig],
  );
  const current = chosen ?? fromTable;
  const choose = (next) => {
    setChosen(next);
    onScenarioIdsChange?.(
      next.all ? undefined : [...next.keys],
      next.all ? [...next.keys] : undefined,
    );
  };
  // Another scenario version may not have the left-out ones: a new pick of it starts from all of it.
  const lastSuite = useRef(selected.suite);
  useEffect(() => {
    if (lastSuite.current === selected.suite) return;
    lastSuite.current = selected.suite;
    if (current.all && current.keys.size)
      choose({ all: true, keys: new Set() });
    // Only a new scenario version resets the pick.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected.suite]);
  const lockedVersion = currentLockedVersion(
    data?.lockedVersions,
    selected.environment,
    selected.suite,
  );
  const runSplit = lockedVersion ? split : null;
  // A split runs whole: its list is locked, and picks made here or in the scenarios table wait until All scenarios.
  const picksSetAside = runSplit && !current.all ? current.keys.size : 0;
  // Every scenario of the picked suite, as the server counts them.
  const suiteTotal = suite?.scenarioCount ?? null;
  // The whole suite with none left out: sent as no list, so a suite of any size runs.
  const runAll = Boolean(runSplit) || (current.all && current.keys.size === 0);
  const runIds = runAll || current.all ? undefined : [...current.keys];
  // The whole suite but these: sent as an exclude list, so a suite of any size runs.
  const leftOut = runAll || !current.all ? undefined : [...current.keys];
  // How many are picked; null until the suite's count is known.
  let pickedCount = runIds?.length ?? null;
  if (leftOut)
    pickedCount = suiteTotal == null ? null : suiteTotal - leftOut.length;
  else if (runAll && !runSplit) pickedCount = suiteTotal;
  // Run-all names no scenarios: the server runs the picked suite whole, or the split's scenarios of it. With
  // versioning on that is a saved version, whose scenarios say how many run.
  const needsMembers =
    runAll &&
    !runSplit &&
    Boolean(picks.suite || (env?.versioning?.enabled && selected.suite));
  // A split's scenarios, from its whole-split plan: readiness reads them by name. The lock's, less those the run
  // can't play now.
  const splitPlan = useRunPlan(env?.id, picks, {
    enabled: open && versionsReady && Boolean(runSplit),
    split: runSplit,
  });
  const splitKeys = runSplit ? splitPlan.data?.scenario_keys ?? null : null;
  if (runSplit) pickedCount = splitKeys?.length ?? null;
  // The list to tick, read a page at a time and searched on the server; a split lists only its own.
  const [search, setSearch] = useState("");
  const searched = useDebounce(search.trim(), KEYS_SETTLE_MS);
  const members = useSuiteMembersPage(env?.id, selected.suite, {
    search: searched,
    split: runSplit,
    enabled: open && versioned && Boolean(selected.suite),
  });
  const listed = useMemo(
    () => members.data?.pages.flatMap((page) => page.items || []),
    [members.data],
  );
  const listedTotal = members.data?.pages[0]?.total ?? null;
  // The list to tick shows once the suite's scenarios are read; it says what runs, so the one-line count steps aside.
  // A split whose scenarios couldn't be read lists none: its failure says why instead.
  const splitFailed = Boolean(runSplit) && splitPlan.isError;
  const checklist =
    versioned &&
    Boolean(selected.suite) &&
    !(members.isError && !members.data) &&
    !splitFailed;
  const isPicked = (key) =>
    runSplit || (current.all ? !current.keys.has(key) : current.keys.has(key));
  const tick = (key) => {
    const keys = new Set(current.keys);
    if (keys.has(key)) keys.delete(key);
    else keys.add(key);
    choose({ all: current.all, keys });
  };

  // Quick ticks in the list ask the server once, when the ticking stops; "*" is every scenario.
  let keysSig = "*";
  if (runIds) keysSig = ["i", ...runIds].join("\n");
  else if (leftOut) keysSig = ["x", ...leftOut].join("\n");
  const settledSig = useDebounce(keysSig, KEYS_SETTLE_MS);
  const [lookupKeys, lookupLeftOut] = useMemo(() => {
    if (settledSig === "*") return [null, null];
    const [kind, ...keys] = settledSig.split("\n");
    return kind === "i" ? [keys, null] : [null, keys];
  }, [settledSig]);
  const keysPending = !runSplit && settledSig !== keysSig;
  // A split is asked about once its own scenarios are known; a failed read of them says why on its own.
  const splitSettled = !runSplit || Boolean(splitKeys);
  // A split runs whole at once: picks still settling from before it don't apply.
  const askKeys = runSplit ? null : lookupKeys;
  const askLeftOut = runSplit ? null : lookupLeftOut;

  const plan = useRunPlan(env?.id, picks, {
    // None of the picks in the split: the blocked line says so, nothing to ask.
    enabled: open && versionsReady && splitSettled,
    scenarioKeys: askKeys,
    excludeKeys: askLeftOut,
    split: runSplit,
    keepPrevious: true,
  });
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
    trials,
    enabled: open && versioned && versionsReady && selectionSettled,
    keepPrevious: true,
  });
  // The last answers stay on screen, dimmed, until the new pick's land; Run waits for them.
  const refreshing =
    keysPending || readiness.isPlaceholderData || plan.isPlaceholderData;
  // An answer about earlier picks says nothing once none is picked.
  const selection = selectionSettled ? readiness.data?.selection : null;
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
  // A refused split is refused whatever scenarios are picked.
  const refusedPlan =
    planRefusal(plan.error) ||
    (splitFailed ? planRefusal(splitPlan.error) : null);
  // Picked scenarios the picked suite lacks: the server names them.
  const unknownPicks =
    readiness.error?.error === "scenario_selection_unknown"
      ? readiness.error.message
      : null;
  // A whole split's plan is the split's own read: its failure already has a note.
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
  } else if (needsMembers && suiteTotal === 0) {
    blocked = COPY.emptySuite(named(suite));
  } else if (!runAll && pickedCount === 0) {
    blocked = RUN_PLAN_COPY.noneSelected;
  }
  // The server caps every run, a whole suite's too, at its scenarios times the repeats.
  if (!blocked && pickedCount) blocked = runsProblem(pickedCount, trials);
  // Tools that reach production are blocked in this controlled test.
  const blockedTools = plan.data ? plan.data.blocked_tools : [];
  if (!blocked && plan.data && !plan.data.runnable)
    blocked = COPY.allBlocked(blockedTools.map((entry) => entry.tool));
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

  const canSubmit =
    !submitting &&
    !refreshing &&
    versionsReady &&
    rerun === "done" &&
    // A failed plan leaves blocking to the run's own refusal.
    (Boolean(plan.data) || planFailed) &&
    !refusedPlan &&
    !splitFailed &&
    !blocked &&
    !seedError &&
    // The server refuses a run while the pair is checked or after its check failed; the section says which.
    !readyView?.holdsRun &&
    !sendingCheck &&
    !unknownPicks &&
    (!needsMembers || suiteTotal !== 0);

  // With readiness, the button says how many run; held ones are never sent, so nothing reads "anyway".
  let runLabel = warnings.length ? COPY.runAnyway : COPY.run;
  // Nothing to run keeps the plain label; the blocked line says why.
  if (selection?.running > 0) runLabel = COPY.runCount(selection.running);
  // Run waits on a read or a check in flight; it says so instead of greying out unexplained.
  const waiting =
    refreshing ||
    sendingCheck ||
    !versionsReady ||
    rerun === "checking" ||
    (!plan.data && !planFailed);
  // A failed split read waits on the user's retry, not on the server.
  if (waiting && !blocked && !splitFailed) runLabel = RUN_PLAN_COPY.waiting;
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
    // Until both defaults exist, send only the user's explicit picks.
    const canPinRuns = data?.defaults?.environment && data?.defaults?.suite;
    onSubmit?.(
      picks,
      runIds,
      canPinRuns ? selected : picks,
      seedValue,
      runSplit,
      leftOut,
    );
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
  const splitRow = lockedVersion && (
    <PlanRow
      label={COPY.split.label}
      labelId="run-split-label"
      htmlFor="run-split"
      detail={splitLine}
    >
      <TextField
        id="run-split"
        select
        size="small"
        value={runSplit || ALL}
        onChange={(e) => {
          setSplit(e.target.value === ALL ? null : e.target.value);
          setSplitTouched(true);
          setDismissedError(error);
        }}
        disabled={submitting}
        SelectProps={{ labelId: "run-split-label" }}
        sx={PICKER_SX}
      >
        <MenuItem value={ALL}>{COPY.split.all}</MenuItem>
        {SPLITS.map((one) => (
          <MenuItem key={one} value={one}>
            {COPY.split.option(one, lockedVersion[one])}
          </MenuItem>
        ))}
      </TextField>
    </PlanRow>
  );

  const agentName = env?.testSubject?.name;
  const pickerField = (piece) => (
    <PlanRow
      key={piece}
      label={RUN_PLAN_COPY.pickers[piece]}
      labelId={`run-pick-${piece}-label`}
      htmlFor={`run-pick-${piece}`}
    >
      <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
        {piece === "agent" && agentName && (
          <Typography noWrap sx={{ typography: "s1", minWidth: 0 }}>
            {agentName}
          </Typography>
        )}
        <TextField
          id={`run-pick-${piece}`}
          select
          size="small"
          value={selected[piece] || ""}
          onChange={(e) => pick(piece, e.target.value)}
          disabled={
            !options[piece].length || submitting || rerun === "fellBack"
          }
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
          sx={PICKER_SX}
        >
          {options[piece].map((version) => (
            <MenuItem key={version.id} value={version.id}>
              {optionLabel(version)}
            </MenuItem>
          ))}
          {piece === "agent" &&
            unoffered.map((version) => (
              <MenuItem key={version.id} value={version.id} disabled>
                {`${named(version)} · ${whyNotOffered(version)}`}
              </MenuItem>
            ))}
        </TextField>
      </Stack>
    </PlanRow>
  );

  // How many scenarios the trials multiply: the server's count once readiness has one, else the picked keys.
  const scenarioCount = Number.isInteger(selection?.running)
    ? selection.running
    : pickedCount;
  const trialsRow = () => (
    <PlanRow label={RUN_PLAN_COPY.trialsLabel} htmlFor="run-trials">
      <Stack direction="row" spacing={1} alignItems="center" minWidth={0}>
        <TextField
          id="run-trials"
          type="number"
          size="small"
          value={trials}
          onChange={(e) => {
            const next = Math.floor(Number(e.target.value));
            if (next >= 1 && next <= MAX_TRIALS) onTrialsChange?.(next);
          }}
          disabled={!onTrialsChange || submitting}
          inputProps={{ min: 1, max: MAX_TRIALS, step: 1 }}
          sx={{
            width: 72,
            "& .MuiInputBase-root": { typography: "s1" },
            "& .MuiInputBase-input": { py: 0.5, textAlign: "right" },
          }}
        />
        {scenarioCount != null && (
          <Typography noWrap sx={{ typography: "s1", color: "text.secondary" }}>
            {RUN_PLAN_COPY.trialsTotal(scenarioCount, trials)}
          </Typography>
        )}
      </Stack>
    </PlanRow>
  );

  const scenarioLine = () => {
    const repeats = trials > 1 ? ` ${COPY.trials(trials)}` : "";
    if (blocked) return null;
    if (!runAll)
      return pickedCount == null
        ? null
        : `${COPY.selectedScenarios(pickedCount)}${repeats}`;
    // The Split row says it.
    if (runSplit) return null;
    if (!selected.suite) return null;
    if (!needsMembers)
      return `${COPY.allCurrentScenarios(named(suite))}${repeats}`;
    if (suiteTotal == null) return null;
    return `${COPY.allScenarios(suiteTotal, named(suite))}${repeats}`;
  };

  // The held-back box names every reason, the blocked tools' among them.
  const blockedToolLines = plan.data && !selection?.held_back?.count && (
    <RunBlockedLine
      blockedTools={blockedTools}
      heldBack={plan.data.held_back}
    />
  );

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
  // Scenarios that use a tool which reaches production can't run in this environment, by key, with the tool.
  const cantRunKeys = Object.fromEntries(
    blockedTools.flatMap((entry) =>
      entry.scenarios.map((one) => [one.key, COPY.blockedTool(entry.tool)]),
    ),
  );

  const body = (close) => {
    if (versions.isLoading) {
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
        <Box>
          {ROW_ORDER.map(pickerField)}
          {splitRow}
          {versioned && (
            <ReadyToRunSection
              envId={env?.id}
              picks={picks}
              keys={selectionKeys}
              exclude={askLeftOut}
              trials={trials}
              readiness={readiness}
              view={readyView}
              selection={selection}
              stale={refreshing}
              nothingPicked={pickedCount === 0}
              focus={focus}
              notes={heldNotes}
              runHeld={Boolean(blocked) || Boolean(readyView?.holdsRun)}
              onSendingChange={setSendingCheck}
              onOpenAgentVersions={
                onOpenAgentVersions &&
                (() => {
                  onOpenAgentVersions();
                  close();
                })
              }
              onGoToChat={onGoToChat}
            />
          )}
          {trialsRow()}
          <PlanFactRows
            env={env}
            evaluations={evaluations}
            onViewWorkers={onViewWorkers}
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
        {!versioned && heldNotes}
        {checklist && (
          <ScenarioChecklist
            members={listed}
            total={listedTotal}
            // The server's count, the last answer kept (dimmed) while new ticks are asked about, so it doesn't jump to
            // the tick count and back; never more than are picked.
            picked={
              Number.isInteger(selection?.running) && pickedCount !== 0
                ? Math.min(selection.running, pickedCount ?? Infinity)
                : pickedCount
            }
            // With none picked, of every one listed.
            asked={pickedCount || suiteTotal}
            allState={
              (runAll && "all") ||
              (current.keys.size || current.all ? "some" : "none")
            }
            query={search}
            onQueryChange={setSearch}
            hasMore={Boolean(members.hasNextPage)}
            loadingMore={members.isFetchingNextPage}
            onLoadMore={() => members.fetchNextPage()}
            loading={members.isLoading}
            isPicked={isPicked}
            heldBack={heldKeys}
            cantRun={cantRunKeys}
            envLabel={environment && named(environment)}
            disabled={submitting}
            // A split runs whole.
            locked={Boolean(runSplit)}
            onToggle={tick}
            onAll={(on) => choose({ all: on, keys: new Set() })}
            onFixHeld={firstHeldArea ? () => fixHeld(firstHeldArea) : null}
          />
        )}
        {checklist && runSplit && (
          <RunPlanNote data-testid="run-split-picks">
            {COPY.split.locked(runSplit, picksSetAside)}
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
            trials={trials}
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
          <RunPlanNote data-testid="rerun-split-fallback">
            {COPY.split.rerunFallback}
          </RunPlanNote>
        )}
        {line && !checklist && (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {line}
          </Typography>
        )}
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
        {unknownPicks && (
          <RunPlanNote
            severity="warning"
            data-testid="run-unknown-picks"
            action={
              <Button
                size="small"
                color="inherit"
                onClick={() => choose({ all: true, keys: new Set() })}
              >
                {COPY.pickAll}
              </Button>
            }
          >
            {unknownPicks}
          </RunPlanNote>
        )}
        {members.isError && !members.data && (
          <RunPlanNote
            severity="warning"
            data-testid="run-members-failed"
            action={
              <Button
                size="small"
                color="inherit"
                onClick={() => members.refetch()}
              >
                {COPY.retryPlan}
              </Button>
            }
          >
            {COPY.membersError}
          </RunPlanNote>
        )}
        {/* A refusal of the split shows as the plan's own error. */}
        {splitFailed && !planRefusal(splitPlan.error) && (
          <RunPlanNote
            severity="warning"
            data-testid="run-split-failed"
            action={
              <Button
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

  return (
    <RunPlanDrawer
      open={open}
      request={request}
      heading={
        selection?.running > 0 ? COPY.runCount(selection.running) : undefined
      }
      subtitle={RUN_PLAN_COPY.subtitle(
        env?.name,
        environment && named(environment),
      )}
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
                onClick={submit}
                disabled={!canSubmit}
                data-testid="run-submit"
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
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    // The agent the environment tests, named beside its version picker.
    testSubject: PropTypes.shape({ name: PropTypes.string }),
  }),
  // Undefined runs every scenario, less excludeIds.
  scenarioIds: PropTypes.arrayOf(PropTypes.string),
  // With scenarioIds undefined, the scenarios left out of the whole suite.
  excludeIds: PropTypes.arrayOf(PropTypes.string),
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
  // {agent, environment, suite} → version id and the split ("train" or "test"), pre-selected (a re-run's versions
  // and split).
  initialPicks: PropTypes.objectOf(PropTypes.string),
  initialSeed: PropTypes.string,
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
  // Only the edge tab shows; the body stays mounted.
  // Changes each time the run plan is asked for.
  request: PropTypes.number,
  collapsed: PropTypes.bool,
  onCollapsedChange: PropTypes.func,
  overBeside: PropTypes.bool,
};
