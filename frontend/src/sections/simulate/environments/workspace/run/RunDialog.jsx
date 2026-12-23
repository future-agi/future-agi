import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Typography } from "@mui/material";
import { CAPABILITY, useCapabilities } from "src/hooks/useCapabilities";
import {
  isVersioningDisabled,
  useDrafts,
} from "src/api/simulate-environments/versions";
import { useGetPersonasPaginated } from "src/api/persona/persona";
import {
  creditLimitInputValue,
  parseCredits,
} from "src/api/simulate-environments/runCost";
import { RUN_DIALOG_COPY as COPY } from "../workspace.constants";
import { named } from "../agents/agentVersionStatus";
import { useMaxRuns } from "../scenarios/trialsLimits";
import { planRefusal } from "./runErrors";
import { RUN_SUBMIT_OUTCOME } from "./liveRunPlan.constants";
import PlanFactRows from "./PlanFactRows";
import { TrialsRow } from "./PlanPickerRows";
import RunPlanChecksSection from "./RunPlanChecksSection";
import RunSubmitOutcomeBanner from "./RunSubmitOutcomeBanner";
import RunBlockedLine from "./RunBlockedLine";
import RunCostSection from "./RunCostSection";
import { validateRunMaxCredits } from "./runCostValidation";
import RunPlanDrawer from "./RunPlanDrawer";
import HeldBackBox from "./HeldBackBox";
import ReadyToRunSection from "./readiness/ReadyToRunSection";
import { RUN_PLAN_COPY } from "./readiness/readiness.constants";
import useRunVersions from "./dialog/useRunVersions";
import useRunScenarios from "./dialog/useRunScenarios";
import useCheckedPlan from "./dialog/useCheckedPlan";
import useRunReadiness from "./dialog/useRunReadiness";
import useRerunFallback from "./dialog/useRerunFallback";
import useRunRefusals from "./dialog/useRunRefusals";
import runBlockedReason, {
  hasNextStep,
  runnerDocsPath,
} from "./dialog/runBlockedReason";
import {
  runnableScenarioCount,
  totalRunCalls,
  trialsScenarioCount,
} from "./dialog/runCounts";
import { runButtonLabel, scenarioLine } from "./dialog/runPlanText";
import runSubmission from "./dialog/runSubmission";
import RunVersionRows, { RunPlanSkeleton } from "./dialog/RunVersionRows";
import RunScenarioSection from "./dialog/RunScenarioSection";
import { RunHoldSummary, RunSizeRows } from "./dialog/RunSummaryRows";
import {
  BlockedNote,
  DraftsNote,
  PlanStatus,
  RefusalNote,
  RerunNotes,
  ScenarioReadNotes,
  VersionsFailedNote,
} from "./dialog/PlanNotes";
import SwitchPrompts from "./dialog/SwitchPrompts";
import RunPlanFooter from "./dialog/RunPlanFooter";

const LIVE_SX = { transition: "opacity 150ms", "&:empty": { display: "none" } };
const DIMMED_SX = { ...LIVE_SX, opacity: 0.5 };

/**
 * @callback RunDialogSubmit
 * @param {import("./dialog/runDialog.types").VersionPicks} picks
 * @param {string[] | undefined} scenarioIds
 * @param {import("./dialog/runDialog.types").VersionPicks} resolvedPicks
 * @param {string | null} seed
 * @param {import("./dialog/runDialog.types").Split | null} split
 * @param {string[] | undefined} leftOut
 * @param {number} [trials]
 * @param {number | null} [maxCredits]
 * @param {string} [personaId]
 * @returns {void}
 */

/**
 * @typedef {object} RunDialogProps
 * @property {boolean} [open]
 * @property {import("./dialog/runDialog.types").RunEnv} [env]
 * @property {string[]} [scenarioIds]
 * @property {string[]} [excludeIds]
 * @property {string[]} [unscorableKeys]
 * @property {number} [trials]
 * @property {(trials: number) => void} [onTrialsChange]
 * @property {(keys?: string[], excluded?: string[]) => void} [onScenarioIdsChange]
 * @property {import("../shell/workspaceShell.types").AppliedEvaluation[]} [evaluations]
 * @property {object[]} [suggestedEvaluations]
 * @property {() => void} [onViewWorkers]
 * @property {import("./dialog/runDialog.types").InitialPicks} [initialPicks]
 * @property {string | null} [initialSeed]
 * @property {number | string | null} [initialMaxCredits]
 * @property {string | null} [initialPersonaId]
 * @property {string | null} [initialPersonaName]
 * @property {() => void} [onClose]
 * @property {() => void} [onOpenAgentVersions]
 * @property {() => void} [onGoToChat]
 * @property {() => void} [onReviewChanges]
 * @property {RunDialogSubmit} [onSubmit]
 * @property {boolean} [submitting]
 * @property {import("./dialog/runDialog.types").RunError | null} [error]
 * @property {import("./unconfirmedSubmissionStore").UnconfirmedSubmission | null} [submitOutcome]
 * @property {(idempotencyKey: string) => void} [onFindSubmittedRun]
 * @property {boolean} [findingSubmittedRun]
 * @property {{ statusCode?: number } | null} [findSubmittedRunError]
 * @property {() => void} [onOpenRunsTab]
 * @property {boolean} [canEdit]
 * @property {boolean} [liveViewEnabled]
 * @property {import("./liveRunPlan.constants").ExecutionLimits | null} [executionLimits]
 * @property {number} [request]
 * @property {boolean} [collapsed]
 * @property {(collapsed: boolean) => void} [onCollapsedChange]
 * @property {boolean} [overBeside]
 */

/**
 * Pick the agent, environment and scenario versions a run uses, see what to
 * watch out for, and start it with the versions shown here. While the server
 * offers Fix, what isn't ready can be sent to the builder chat from here. When
 * the picked pair is locked, the run can take its train or test split.
 *
 * @param {RunDialogProps} props
 */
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
  const versions = useRunVersions(env, { open, initialPicks });
  const { versioned, data, versionsReady, selected, picks, environment } =
    versions;
  // Sealed release compositions have their own run plan; authored readiness
  // requires draft/default pointers that these environments intentionally lack.
  const authored = versioned && !env?.composition;
  const { data: drafts } = useDrafts(env?.id, {
    enabled: open && authored,
  });
  const maxRuns = useMaxRuns();
  const [personaId, setPersonaId] = useState(initialPersonaId || "");
  const envPersonaChannel =
    env?.agentType === "voice" ? "voice" : env?.agentType ? "text" : null;
  const { data: personasPage } = useGetPersonasPaginated({
    page: 1,
    pageSize: 100,
    simulationType: envPersonaChannel,
    enabled: Boolean(open && env?.id),
  });
  const savedPersonas = personasPage?.results ?? [];
  // The split the user wants; it applies only while the picked pair is locked.
  const [split, setSplit] = useState(() => {
    const initialSplit = initialPicks?.split || null;
    if (env?.benchmarkRelease?.testOnly && initialSplit === "train") {
      return null;
    }
    return initialSplit;
  });
  const [splitTouched, setSplitTouched] = useState(false);
  // Empty keeps the environment's seed; sent as typed so the server validates it.
  const [seed, setSeed] = useState(() => initialSeed ?? "");
  const seedValue = seed.trim() || null;
  // Per-run credit limit at list rates; seeded from initialMaxCredits or the workspace max.
  // A run's saved limit can arrive as decimal text ("100.00"); it reads as 100.
  const initialLimit = parseCredits(initialMaxCredits);
  const [maxCreditsInput, setMaxCreditsInput] = useState(() =>
    creditLimitInputValue(initialLimit),
  );
  // Whose limit the field shows: the workspace's maximum, the one this run was saved with, or what the person typed.
  // Only the first two are moved to fit the plan.
  const [limitFrom, setLimitFrom] = useState(() =>
    initialLimit != null ? "saved" : "maximum",
  );
  // Per piece, the fix's saved version whose switch prompt was turned down.
  const [kept, setKept] = useState({});
  const [trialsProblem, setTrialsProblem] = useState(null);

  const scenarios = useRunScenarios({
    env,
    open,
    versions,
    split,
    scenarioIds,
    excludeIds,
    onChange: onScenarioIdsChange,
  });
  const { splitPlan, splitFailed, showsList } = scenarios;
  const { runIds, leftOut, pickedCount, runSplit, suiteTotal, needsMembers } =
    scenarios.request;
  const { askLeftOut } = scenarios.pick;
  const checkedPlan = useCheckedPlan({
    env,
    open,
    versions,
    scenarios,
    trials: effectiveTrials,
    liveViewEnabled,
  });
  const {
    plan,
    changed,
    warnings,
    refusedPlan,
    planFailed,
    planReadinessLines,
    planBlockers,
    hasPlanBlockers,
    hasPlanChecks,
    blockedTools,
  } = checkedPlan;
  const planCost = plan.data?.cost ?? null;
  const planMaxAllowed = parseCredits(planCost?.max_allowed);
  useEffect(() => {
    if (
      limitFrom !== "maximum" ||
      !planCost ||
      planCost.reason === "billing_off"
    ) {
      return;
    }
    if (planMaxAllowed != null) {
      setMaxCreditsInput(creditLimitInputValue(planMaxAllowed));
    }
  }, [limitFrom, planCost, planMaxAllowed]);
  useEffect(() => {
    if (
      limitFrom === "saved" &&
      initialLimit != null &&
      planMaxAllowed != null &&
      initialLimit > planMaxAllowed &&
      maxCreditsInput === creditLimitInputValue(initialLimit)
    ) {
      setMaxCreditsInput(creditLimitInputValue(planMaxAllowed));
    }
  }, [limitFrom, initialLimit, planMaxAllowed, maxCreditsInput]);
  const {
    readiness,
    readyView,
    selection,
    selectionKeys,
    selectionSettled,
    areaOf,
    focus,
    fixHeld,
    fixOffered,
    fixRun,
    fixActive,
    unknownPicks,
  } = useRunReadiness({
    env,
    open,
    authored,
    versions,
    scenarios,
    plan: plan.data,
    trials: effectiveTrials,
  });
  // The last answers stay on screen, dimmed, until the new pick's land; Run waits for them.
  const refreshing =
    scenarios.pick.pending ||
    readiness.isPlaceholderData ||
    plan.isPlaceholderData;
  // From a Re-check click until the server says it is checking, Run waits too.
  const [sendingCheck, setSendingCheck] = useState(false);
  const { rerun, agentFellBack, settleRerun } = useRerunFallback({
    initialPicks,
    versions,
    checkedPlan,
    setSplit,
  });

  const scope = { ...scenarios.request, selection };
  const blocked = runBlockedReason(scope, {
    plan: plan.data,
    trials: effectiveTrials,
    maxRuns,
    unscorableKeys,
    liveViewEnabled,
    hasPlanBlockers,
  });

  const pairChecking = readyView?.state === "checking";
  const {
    dismissRefusal,
    seedError,
    limitServerError,
    pickerError,
    dialogError,
    errorText,
    notCreatedError,
  } = useRunRefusals({
    error,
    refusedPlan: rerun === "checking" ? null : refusedPlan,
    pairChecking,
    liveViewEnabled,
  });
  const voice = env?.agentType != null ? env.agentType === "voice" : undefined;
  const maxCreditsValidation = validateRunMaxCredits(
    maxCreditsInput,
    planCost,
    voice,
  );
  const isSubmitUnconfirmed =
    liveViewEnabled &&
    submitOutcome?.code === RUN_SUBMIT_OUTCOME.RUN_SUBMIT_UNCONFIRMED;
  const blockedForLivePlan =
    Boolean(blocked) ||
    (Boolean(plan.data) && !plan.data.runnable) ||
    hasPlanBlockers ||
    Boolean(readyView?.holdsRun) ||
    selection?.running === 0;
  const runnable = liveViewEnabled
    ? runnableScenarioCount(scope, {
        held: blockedForLivePlan,
        plan: plan.data,
        trials,
      })
    : null;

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
    (!liveViewEnabled || runnable !== 0) &&
    !seedError &&
    !maxCreditsValidation.error &&
    !trialsProblem &&
    // The server refuses a run while the pair is checked or after its check failed; the section says which.
    !readyView?.holdsRun &&
    !sendingCheck &&
    !unknownPicks &&
    (!needsMembers || suiteTotal !== 0);
  const waiting =
    refreshing ||
    sendingCheck ||
    !versionsReady ||
    rerun === "checking" ||
    (!plan.data && !planFailed && !refusedPlan);
  const runLabel = runButtonLabel(scope, {
    blocked,
    hasWarnings: warnings.length > 0,
    runnable,
    waiting: waiting && !blocked && !splitFailed,
    tryAgain: Boolean(notCreatedError),
    submitting,
  });

  const pick = (piece, id) => {
    // While Fix is offered, a pick on the default follows it when the default moves; otherwise a pick stays pinned.
    versions.setOverrides(({ [piece]: _, ...rest }) =>
      fixOffered && id === versions.defaultId(piece)
        ? rest
        : { ...rest, [piece]: id },
    );
    dismissRefusal();
    settleRerun();
  };

  const submit = () => {
    if (!canSubmit) return;
    onSubmit?.(
      ...runSubmission({
        picks,
        selected,
        defaults: data?.defaults,
        scenarioIds: env?.composition
          ? plan.data?.scenario_keys ?? runIds
          : runIds,
        leftOut,
        seed: seedValue,
        split: runSplit,
        benchmarkTrials: benchmarkLockedRepeats,
        maxCredits: maxCreditsValidation.value,
        personaId,
      }),
    );
  };

  const splitDropped =
    Boolean(initialPicks?.split) &&
    !splitTouched &&
    rerun !== "checking" &&
    Boolean(data) &&
    !runSplit;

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

  const body = (close) => {
    if (versioned && versions.isLoading) return <RunPlanSkeleton />;
    if (versions.lookupFailed)
      return <VersionsFailedNote onRetry={() => versions.refetch()} />;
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
    const line =
      !showsList &&
      scenarioLine(scope, {
        blocked,
        held: blockedForLivePlan,
        plan: plan.data,
        trials: effectiveTrials,
        trialsLocked: Boolean(benchmarkLockedRepeats),
        runnable,
        liveViewEnabled,
      });
    return (
      <>
        <Box>
          <RunVersionRows
            env={env}
            versions={versions}
            scope={scope}
            blocked={blocked}
            refusedPiece={pickerError}
            refusal={errorText}
            pickersOff={rerun === "fellBack"}
            submitting={submitting}
            onPick={pick}
            onSplit={(next) => {
              setSplit(next);
              setSplitTouched(true);
              dismissRefusal();
            }}
          />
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
                (selection?.running === 0 && !hasNextStep(selection))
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
            scenarioCount={trialsScenarioCount(scope)}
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
                      dismissRefusal();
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
                dismissRefusal();
              },
            }}
          />
        </Box>
        <RunCostSection
          cost={planCost}
          value={maxCreditsInput}
          onChange={(next) => {
            setMaxCreditsInput(next);
            setLimitFrom("typed");
            dismissRefusal();
          }}
          totalCalls={totalRunCalls(scope, {
            listed: scenarios.listed,
            trials: effectiveTrials,
          })}
          voice={voice}
          disabled={submitting}
          serverError={limitServerError}
        />
        {!showReadySection && heldNotes}
        {showsList && (
          <RunScenarioSection
            scenarios={scenarios}
            scope={scope}
            blockedTools={blockedTools}
            runRefused={Boolean(plan.data) && !plan.data.runnable}
            hasUnknownPicks={Boolean(unknownPicks)}
            environment={environment}
            areaOf={areaOf}
            disabled={submitting}
            onFixHeld={fixHeld}
          />
        )}
        {fixOffered && (
          <SwitchPrompts
            envId={env.id}
            versions={versions}
            fixRun={fixRun}
            kept={kept}
            scenarioIds={scenarioIds}
            selectionKeys={selectionKeys}
            leftOut={askLeftOut}
            trials={effectiveTrials}
            enabled={selectionSettled}
            onSwitch={pick}
            onKeep={(piece, id) => setKept((all) => ({ ...all, [piece]: id }))}
          />
        )}
        <RerunNotes
          fellBack={rerun === "fellBack"}
          agentOnly={agentFellBack}
          splitDropped={splitDropped}
          onAccept={() => {
            versions.setOverrides(selected);
            settleRerun();
          }}
        />
        {line && (
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {line}
          </Typography>
        )}
        {liveViewEnabled && blockedForLivePlan && (
          <RunHoldSummary
            scope={scope}
            blocked={blocked}
            plan={plan.data}
            planBlockers={planBlockers}
            readyView={readyView}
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
        {liveViewEnabled && (
          <RunSizeRows
            scope={scope}
            held={blockedForLivePlan}
            plan={plan.data}
            runnable={runnable}
            trials={trials}
            shownTrials={effectiveTrials}
            env={env}
            executionLimits={executionLimits}
          />
        )}
        {drafts?.any && !(fixOffered && fixActive) && (
          <DraftsNote
            drafts={drafts}
            fixOffered={fixOffered}
            fixRun={fixRun}
            onReviewChanges={onReviewChanges}
          />
        )}
        {blockedToolLines}
        {blocked && (
          <BlockedNote reason={blocked} docsPath={runnerDocsPath(plan.data)} />
        )}
        <ScenarioReadNotes
          unknownPicks={unknownPicks}
          members={scenarios.members}
          failedSplit={
            splitFailed && !planRefusal(splitPlan.error) ? runSplit : null
          }
          onPickAll={() => scenarios.pick.pickAll(true)}
          onRetrySplit={() => splitPlan.refetch()}
        />
        <PlanStatus
          loading={plan.isLoading}
          failed={planFailed}
          warnings={warnings}
          onRetry={() => plan.refetch()}
        />
      </>
    );
  };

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
      <RunPlanDrawer
        open={open}
        request={request}
        heading={
          liveViewEnabled && runnable != null
            ? COPY.runCount(runnable)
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
          <RunPlanFooter
            runLabel={runLabel}
            canSubmit={canSubmit}
            submitting={submitting}
            pairChecking={pairChecking}
            onCancel={close}
            onRun={submit}
          />
        )}
      >
        {(close) => (
          <>
            {body(close)}
            {dialogError && <RefusalNote>{errorText}</RefusalNote>}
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
