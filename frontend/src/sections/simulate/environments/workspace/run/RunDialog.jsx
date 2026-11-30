import PropTypes from "prop-types";
import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  VERSION_PIECES,
  isVersioningDisabled,
  currentLockedVersion,
  useDrafts,
  useEnvironmentVersions,
  useRunPlan,
  useSuiteMembers,
} from "src/api/simulate-environments/versions";
import { useReadiness } from "src/api/simulate-environments/readiness";
import { DRAFTS_COPY, RUN_DIALOG_COPY as COPY } from "../workspace.constants";
import { inlineRunError, planRefusal, seedRefusal } from "./runErrors";
import RunBlockedLine from "./RunBlockedLine";
import RunSeedLine from "./RunSeedLine";
import { named } from "../agents/agentVersionStatus";
import HeldBackBox from "./HeldBackBox";
import ChangedSinceProvedBox from "./ChangedSinceProvedBox";
import ReadyToRunSection from "./readiness/ReadyToRunSection";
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

const SPLITS = ["train", "test"];
const ALL = "all";

const optionLabel = (version) =>
  version.isDefault ? `${named(version)} (${COPY.default})` : named(version);

/**
 * Pick the agent, environment and scenario versions a run uses, see what to
 * watch out for, and start it with the versions shown here. When the picked
 * pair is locked, the run can take its train or test split.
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
  onSubmit,
  submitting = false,
  error = null,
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
    trials,
    enabled: open && versioned && versionsReady && selectionSettled,
  });
  const selection = readiness.data?.selection;
  const readyView = useMemo(
    () => (readiness.data ? readinessView(readiness.data) : null),
    [readiness.data],
  );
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

  const submitError =
    error && error !== dismissedError ? inlineRunError(error) : null;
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
    versionsReady &&
    rerun === "done" &&
    // A failed plan leaves blocking to the run's own refusal.
    (Boolean(plan.data) || planFailed) &&
    !refusedPlan &&
    !blocked &&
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
  if (submitting) runLabel = COPY.starting;

  const pick = (piece, id) => {
    setOverrides((current) => ({ ...current, [piece]: id }));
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
    );
  };

  // A re-run's split that its versions can no longer take.
  const splitDropped =
    Boolean(initialPicks?.split) &&
    !splitTouched &&
    rerun !== "checking" &&
    Boolean(data) &&
    !runSplit;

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
      {SPLITS.map((one) => (
        <MenuItem key={one} value={one}>
          {COPY.split.option(one, lockedVersion[one])}
        </MenuItem>
      ))}
    </TextField>
  );

  const pickerField = (piece) => (
    <TextField
      key={piece}
      select
      fullWidth
      size="small"
      label={COPY.pieces[piece]}
      value={selected[piece] || ""}
      onChange={(e) => pick(piece, e.target.value)}
      disabled={!options[piece].length || submitting || rerun === "fellBack"}
      SelectProps={{
        displayEmpty: true,
        renderValue: (id) => {
          const version = options[piece].find((one) => one.id === id);
          return version ? optionLabel(version) : COPY.none;
        },
      }}
      InputLabelProps={{ shrink: true }}
      error={pickerError === piece}
      helperText={pickerError === piece ? errorText : undefined}
    >
      {options[piece].map((version) => (
        <MenuItem key={version.id} value={version.id}>
          {optionLabel(version)}
        </MenuItem>
      ))}
    </TextField>
  );

  const scenarioLine = () => {
    const repeats = trials > 1 ? ` ${COPY.trials(trials)}` : "";
    if (blocked) return null;
    if (!runAll) return `${COPY.selectedScenarios(runIds.length)}${repeats}`;
    if (runSplit) {
      const line = COPY.split.line(
        runSplit,
        splitKeys?.length ?? lockedVersion[runSplit],
        lockedVersion.label,
      );
      return `${line}${repeats}`;
    }
    if (!selected.suite) return null;
    if (!needsMembers)
      return `${COPY.allCurrentScenarios(named(suite))}${repeats}`;
    if (members.isLoading) return COPY.membersLoading;
    if (!memberKeys) return null;
    return `${COPY.allScenarios(memberKeys.length, named(suite))}${repeats}`;
  };

  // The held-back box names every reason, the blocked tools' among them.
  const blockedToolLines = plan.data && !selection?.held_back?.count && (
    <RunBlockedLine
      blockedTools={blockedTools}
      heldBack={plan.data.held_back}
    />
  );

  const body = () => {
    if (versions.isLoading) {
      return (
        <Stack direction="row" spacing={1} alignItems="center">
          <CircularProgress size={16} />
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {COPY.loading}
          </Typography>
        </Stack>
      );
    }
    if (lookupFailed) {
      return (
        <Alert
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
        </Alert>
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
        {PICKABLE.map(pickerField)}
        {splitField}
        {rerun === "fellBack" && (
          <Alert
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
          </Alert>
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
        {selection && !blocked && Number.isInteger(selection.running) && (
          <Typography
            data-testid="run-will-run"
            sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}
          >
            {COPY.willRun(selection.running, selection.requested)}
          </Typography>
        )}
        {versioned && (
          <ReadyToRunSection
            envId={env?.id}
            picks={picks}
            keys={selectionKeys}
            trials={trials}
            readiness={readiness}
            view={readyView}
            onSendingChange={setSendingCheck}
            onOpenAgentVersions={onOpenAgentVersions}
          />
        )}
        <HeldBackBox
          shownRows={readyView?.open.map((line) => line.rowId)}
          selection={selection}
        />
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
        {drafts?.any && (
          <Alert severity="info" data-testid="run-drafts-note">
            {DRAFTS_COPY.notInRun}
          </Alert>
        )}
        {blockedToolLines}
        {blocked && (
          <Typography
            sx={{ typography: "s2", color: "error.main" }}
            data-testid="run-blocked"
          >
            {blocked}
          </Typography>
        )}
        {members.isError && !members.data && (
          <Typography sx={{ typography: "s2", color: "error.main" }}>
            {COPY.membersError}
          </Typography>
        )}
        {missing.length > 0 && !blocked && (
          <Alert severity="warning">
            {COPY.notInSuite(missing, named(suite))}
          </Alert>
        )}
        {/* Kept rendered while empty so the live region is announced. */}
        <Stack
          spacing={2}
          aria-live="polite"
          data-testid="run-plan"
          sx={{ "&:empty": { mt: 0 } }}
        >
          {plan.isLoading && (
            <Stack direction="row" spacing={1} alignItems="center">
              <CircularProgress size={14} />
              <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                {COPY.checking}
              </Typography>
            </Stack>
          )}
          {planFailed && (
            <Alert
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
            </Alert>
          )}
          {warnings.map((warning) => (
            <Alert
              key={`${warning.code}:${warning.piece || ""}`}
              severity="warning"
              data-testid="run-warning"
            >
              {warning.message}
            </Alert>
          ))}
        </Stack>
      </>
    );
  };

  return (
    <Dialog
      data-scenario-run-dialog=""
      open={open}
      onClose={submitting ? undefined : onClose}
      fullWidth
      maxWidth="xs"
    >
      <DialogTitle sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}>
        {COPY.title}
      </DialogTitle>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          {body()}
          {dialogError && (
            <Alert severity="error" data-testid="run-error">
              {errorText}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={submitting}>
          {COPY.cancel}
        </Button>
        <Button variant="contained" onClick={submit} disabled={!canSubmit}>
          {runLabel}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

RunDialog.propTypes = {
  open: PropTypes.bool,
  env: PropTypes.shape({
    id: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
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
  // (picks, scenarioIds, resolved version ids, seed or null, split or null)
  onSubmit: PropTypes.func,
  submitting: PropTypes.bool,
  error: PropTypes.object,
};
