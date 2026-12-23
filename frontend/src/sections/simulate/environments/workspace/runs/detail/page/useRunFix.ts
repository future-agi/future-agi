import { useId, useState } from "react";

import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useDebugAnalysis } from "src/api/simulate-environments/runDetail";
import {
  epochTargets,
  epochTargetsNote,
  useFixLaunchOptions,
} from "src/api/simulate-environments/fixRuns";
import { useCodingAgentAttemptsEnabled } from "src/api/simulate-environments/codingAgent";
import type { AgentFixLaunchOptionsApi } from "src/generated/api-contracts/api.schemas";
import {
  UNKNOWN_COUNTS_REASON,
  debugFailuresBlockedReason,
} from "src/api/simulate-environments/debugFailuresRule";
import { isCodeSource } from "../../../overview/agentLine";
import { debugFailuresTooltip } from "../debugCostTooltip";
import type { RunIdentity, RunPageEnv, RunStats } from "./runPage.types";

interface RunFixInput {
  env: RunPageEnv;
  executionId: string;
  identity: RunIdentity | null;
  stats: RunStats;
  live: boolean;
  runPending: boolean;
  canRun: boolean;
}

interface FixTargets {
  keys?: string[];
  note?: string;
}

/**
 * What a finished run offers to fix its failures (a diagnosis, Run Epoch, a
 * coding agent's brief), why it can't, and which of their dialogs is open. The
 * header, the Insights tab and the dialogs all read it, so the page holds it.
 */
export function useRunFix({
  env,
  executionId,
  identity,
  stats,
  live,
  runPending,
  canRun,
}: RunFixInput) {
  const [debugging, setDebugging] = useState(false);
  const [fixLaunching, setFixLaunching] = useState(false);
  const [briefOpen, setBriefOpen] = useState(false);
  // Set by Run Epoch: the imported failing cases the fix starts from.
  const [fixTargets, setFixTargets] = useState<FixTargets | null>(null);

  const { allowed: fixAllowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const fixRun = identity?.fixRun ?? null;
  // A new diagnosis needs enough connected calls and a failing one; the server
  // refuses the rest. Judged once the run has loaded; until then the server's refusal
  // is the guard, and the drawer shows it. An unknown connected count fails closed
  // here, even if a cached KPI read says a call failed; the shared rule stays open.
  const ruleBlocked: string | null = identity
    ? stats.connected == null
      ? UNKNOWN_COUNTS_REASON
      : debugFailuresBlockedReason({
          connectedCalls: stats.connected,
          failingCalls: stats.failingCalls,
        }) ??
        (stats.failingCalls == null
          ? "Waiting for the run’s Debug counts."
          : null)
    : null;
  // The header launches from failing cases without opening the diagnosis drawer.
  const launchOptions = useFixLaunchOptions(executionId, {
    enabled: fixAllowed && !!identity && !live && !fixRun,
  });
  const fixOptions: AgentFixLaunchOptionsApi | undefined =
    launchOptions.options;
  const headerLaunchOpen = fixLaunching && !!fixTargets;
  // Read-only GET on finished non-fix runs so the Debug failures button shows
  // its credit estimate (or "Already analysed · free to view") and so a run
  // the rule blocks still stays openable when it already holds a diagnosis.
  const readDiagnosis =
    headerLaunchOpen || (canRun && !!identity && !live && !fixRun);
  // Only poll the full report while the drawer or header Run Epoch dialog is
  // open; otherwise a one-shot read is enough for button state and credit estimate.
  const diagnosis = useDebugAnalysis(readDiagnosis ? executionId : null, {
    poll: debugging || headerLaunchOpen,
  });
  // Allow opening the drawer to retry when the initial read of an existing
  // diagnosis failed; only block when we confirmed no diagnosis exists yet.
  const debugChecking = Boolean(
    canRun && !live && (runPending || (ruleBlocked && diagnosis.isLoading)),
  );
  const debugBlocked =
    ruleBlocked &&
    !diagnosis.isLoading &&
    !diagnosis.loadError &&
    diagnosis.analysis.status === "not_requested"
      ? ruleBlocked
      : null;
  const debugBlockedReasonId = useId();
  const showDebugBlockedReason = Boolean(
    !fixRun && canRun && !live && debugBlocked,
  );
  const debugTooltip = debugFailuresTooltip({
    canRun,
    live,
    debugBlocked,
    analysis: diagnosis.analysis,
  });
  const epoch = epochTargets(fixOptions);
  const importedCount = epoch.imported.length;
  // Both fixes start from a finished run's failing cases; a run with none has
  // nothing to fix, and the server refuses it.
  const fixable =
    !!identity &&
    !live &&
    !fixRun &&
    !!fixOptions?.scenarios?.some((one) => one.failing_sub_goals?.length);
  // Non-code / hosted platform agents (Vapi, Retell, endpoint) cannot run Epoch;
  // Debug failures remains available for diagnosis only.
  const diagnosisOnly =
    fixOptions?.blocked?.code === "fix_agent_not_editable" ||
    env?.agentMode === "connect_only" ||
    Boolean(env?.source?.kind && !isCodeSource(env.source));
  const canOfferEpoch = Boolean(
    fixAllowed && fixable && !diagnosisOnly && !env?.benchmarkRelease?.testOnly,
  );
  // A person's own coding agent fixes a finished run from its brief, gated as the
  // Epoch page's "Copy for coding agent" is. Only the header offers it: Debug
  // failures charges for a diagnosis, and the brief needs none.
  const codingAgentOn = useCodingAgentAttemptsEnabled();
  const canOfferCodingAgent = codingAgentOn && fixable && !diagnosisOnly;

  const launchFrom = (targets: FixTargets | null) => {
    setFixTargets(targets);
    setFixLaunching(true);
  };

  return {
    fixAllowed,
    diagnosisOnly,
    canOfferEpoch,
    canOfferCodingAgent,
    importedCount,
    ruleBlocked,
    debugChecking,
    debugBlocked,
    debugBlockedReasonId,
    showDebugBlockedReason,
    debugTooltip,
    debugging,
    openDebug: () => setDebugging(true),
    closeDebug: () => setDebugging(false),
    briefOpen,
    openBrief: () => setBriefOpen(true),
    closeBrief: () => setBriefOpen(false),
    fixLaunching,
    fixTargets,
    closeLaunch: () => setFixLaunching(false),
    launchFromHeader: () =>
      launchFrom({
        keys: importedCount ? epoch.keys : undefined,
        note: importedCount ? epochTargetsNote(epoch) : undefined,
      }),
    launchFromDiagnosis: () => {
      setDebugging(false);
      launchFrom(null);
    },
    launchFromFinding: ({
      scenarioKeys,
      brief,
    }: {
      scenarioKeys: string[];
      brief?: string;
    }) => {
      // Only a case that failed can be a target: a passing one is also a
      // must-pass case, and the server refuses a fix whose targets passed.
      const fixable = new Set(
        (fixOptions?.scenarios ?? [])
          .filter((one) => one.failing_sub_goals?.length)
          .map((one) => one.key),
      );
      const keys = scenarioKeys.filter((key) => fixable.has(key));
      // With none of the finding's cases fixable the form opens on its own
      // suggestion, so the finding's brief does not go beside cases it
      // does not describe.
      launchFrom({
        keys: keys.length ? keys : undefined,
        note: keys.length ? brief || undefined : undefined,
      });
    },
    diagnosisUnavailable:
      headerLaunchOpen &&
      !diagnosis.isLoading &&
      !diagnosis.loadError &&
      diagnosis.analysis.status !== "completed",
  };
}

export type RunFix = ReturnType<typeof useRunFix>;
