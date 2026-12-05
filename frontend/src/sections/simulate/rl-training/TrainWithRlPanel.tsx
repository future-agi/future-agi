import { useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Box, Button, Stack, Typography } from "@mui/material";

import { useEnvironmentRuns } from "src/api/simulate-environments/runs";
import { useHarnessScenarios } from "src/api/simulate-environments/scenariosHooks";
import { currentLockedVersion, useEnvironmentVersions, useRunPlan as useRunPlanJs } from "src/api/simulate-environments/versions";
import { HOST_API } from "src/config-global";
import EmptyState from "src/components/empty-state";
import { paths } from "src/routes/paths";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

import JourneyRail from "./components/JourneyRail";
import PrototypeBanner from "./components/PrototypeBanner";
import { Panel } from "./components/StageFrame";
import TroubleshootDrawer from "./components/TroubleshootDrawer";
import { useCheckKey, useRlAccess, useRlPreviewState, useRlSessionFacts, useSplitPreview, useTrainerKey, type RlDataEnv } from "./rlApi";
import type { ReleaseChecks, RlCtx, RlLockedVersion, StartRun } from "./rlContext";
import { examPair } from "./rlContext";
import type { RlActionKind } from "./rlErrors";
import type { HandoffInput } from "./rlHandoff";
import { RL_STAGE_PARAM } from "./rlLogic";
import { routeFor, routeInUse } from "./rlRoute";
import { passRulesOf, toRlScenarios } from "./rlScenarios";
import { RL_COPY, RL_STAGES, type RlStageId } from "./rlTraining.constants";
import type { RlEnv, RlRunRow, RlSet } from "./rlTypes";
import AgentStage from "./stages/AgentStage";
import ExamStage from "./stages/ExamStage";
import GradingStage from "./stages/GradingStage";
import ReadyStage from "./stages/ReadyStage";
import ResultsStage from "./stages/ResultsStage";
import SendBackStage from "./stages/SendBackStage";
import SplitStage from "./stages/SplitStage";
import TrainStage from "./stages/TrainStage";
import TryStage from "./stages/TryStage";
import { stageDone, useRlJourney } from "./useRlJourneyStore";

interface TrainWithRlPanelProps {
  // The full workspace environment: testSubject, source, connector, subGoals, workers, tools, surface, versioning, platform.
  env: RlEnv;
  backed: boolean;
  onGo?: (tab: string, extra?: Record<string, string>) => void;
  // The workspace's real run dialog: (scenario keys, repeats, { initialPicks: { split } }).
  onStartRun?: StartRun;
  // The workspace's scenario rows, used until the scenarios list answers.
  scenarios?: unknown[] | null;
  // Overrides the role check (the preview's viewer state).
  canEdit?: boolean;
}

const isStage = (v: string | null): v is RlStageId => RL_STAGES.some((s) => s.id === v);
// The RL screens read up to this many scenarios; the list caps a page at 100.
const SCENARIO_PAGE = 100;
const NO_ROWS: unknown[] = [];
// The JS hook, typed for what this tab passes it.
const useRunPlan = useRunPlanJs as unknown as (
  envId: string,
  picks: Record<string, string>,
  opts: { enabled?: boolean; split?: "train" | "test" | null },
) => { data?: { scenario_keys?: string[] }; isLoading: boolean };

/*
  The environment's "Train with RL" tab: a guide through nine steps under a rail
  that shows where each happens. It gathers the real facts once (scenarios,
  pass rules, versions and lock, the run plan's split, runs) and passes them
  to the step on screen; RL data dev can't answer yet comes through rlApi.ts.
  The step is in the URL (?stage=), so any step can be linked to.
*/
export default function TrainWithRlPanel({ env, backed, onGo, onStartRun, scenarios: fallbackRows, canEdit: canEditProp }: TrainWithRlPanelProps) {
  const navigate = useNavigate();
  const journey = useRlJourney(env.id);
  const access = useSimulationAccess();
  const preview = useRlPreviewState();
  const canEdit = preview === "viewer" ? false : canEditProp ?? access.canEdit;
  const [params, setParams] = useSearchParams();
  const fromUrl = params.get(RL_STAGE_PARAM);
  const stage: RlStageId = isStage(fromUrl) ? fromUrl : journey.stage;
  const [troubleshootAt, setTroubleshootAt] = useState<RlStageId | null>(null);

  // Scenarios: the real list (live), else the workspace's rows.
  const list = useHarnessScenarios({ jobId: backed ? env.id : undefined, page: 0, pageSize: SCENARIO_PAGE, groupBy: undefined, ordering: undefined });
  const rows = (list.data?.rows as unknown[] | undefined) ?? fallbackRows ?? NO_ROWS;
  const scenarios = useMemo(() => toRlScenarios(rows), [rows]);
  const rules = useMemo(() => passRulesOf(env.subGoals, scenarios), [env.subGoals, scenarios]);
  const dataEnv: RlDataEnv = useMemo(() => ({ id: env.id, name: env.name, scenarios, rules }), [env.id, env.name, scenarios, rules]);

  // Versions and the lock (live).
  const versions = useEnvironmentVersions(env.id, { enabled: backed });
  const data = versions.data as
    | {
        lockedVersions: RlLockedVersion[];
        defaults: Record<string, { id: string; label: string | null; releaseChecks?: ReleaseChecks | null } | null>;
      }
    | undefined;
  const lockedVersions = data?.lockedVersions ?? [];
  // The lock that counts is the one on today's default pair; an edit makes new,
  // unlocked defaults, and the run dialog then ignores the old lock's split.
  const locked =
    (currentLockedVersion(lockedVersions, data?.defaults?.environment?.id, data?.defaults?.suite?.id) as RlLockedVersion | null) ?? null;
  const staleLock = locked ? null : lockedVersions.find((v) => !v.unlockedAt) ?? null;
  const lastUnlocked = lockedVersions.find((v) => v.unlockedAt) ?? null;
  const releaseChecks = data?.defaults?.environment?.releaseChecks ?? null;

  // The sets: once locked, the run plan names each split's members (live); before, the proposal (sample).
  const picks: Record<string, string> = locked ? { environment: locked.environmentVersionId, suite: locked.suiteVersionId } : {};
  const trainPlan = useRunPlan(env.id, picks, { enabled: Boolean(locked), split: "train" });
  const testPlan = useRunPlan(env.id, picks, { enabled: Boolean(locked), split: "test" });
  const preview3 = useSplitPreview(dataEnv);
  const sets = useMemo(() => {
    if (!locked) return preview3.data.sets;
    const testKeys = new Set<string>(testPlan.data?.scenario_keys ?? []);
    const trainKeys = new Set<string>(trainPlan.data?.scenario_keys ?? []);
    // A scenario in neither plan is not part of this lock: it has no set.
    const out: Record<string, RlSet> = {};
    scenarios.forEach((s) => {
      if (testKeys.has(s.key)) out[s.key] = "test";
      else if (trainKeys.has(s.key)) out[s.key] = "train";
    });
    return out;
  }, [locked, preview3.data.sets, testPlan.data, trainPlan.data, scenarios]);

  // Runs (live).
  const runsQuery = useEnvironmentRuns(env, undefined, { page: 0, pageSize: 25 }) as { runs?: RlRunRow[]; isLoading?: boolean };
  const runs = runsQuery.runs ?? [];

  const fit = routeFor(env);
  const route = routeInUse(fit, journey.route);

  // Facts for the rail.
  const key = useTrainerKey(env.id);
  const check = useCheckKey(env.id, { locked: Boolean(locked) });
  const rlAccess = useRlAccess(dataEnv, sets);
  const session = useRlSessionFacts().factsFor(env.id);
  const lastTry = journey.lastTry;
  const hasLiveTry = Boolean(
    lastTry?.player === "agent" &&
      runs.some((r) => lastTry.scenarioKey && r.scenarioIds.includes(lastTry.scenarioKey) && r.runState === "finished"),
  );
  const done = stageDone(journey, {
    routeAllowed: route != null,
    hasTry: session.hasTry || hasLiveTry,
    locked: Boolean(locked),
    keyChecked: Boolean(key.data && check.data?.ok),
    firstAttempt: Boolean(rlAccess.data.first),
    hasExamRun: Boolean(examPair(runs, locked?.id ?? null).exam),
  });

  const top = useRef<HTMLDivElement>(null);
  const go = (next: RlStageId) => {
    journey.set({ stage: next });
    setParams(
      (prev) => {
        const p = new URLSearchParams(prev);
        p.set(RL_STAGE_PARAM, next);
        return p;
      },
      { replace: true },
    );
  };
  useEffect(() => {
    top.current?.scrollIntoView?.({ block: "start" });
  }, [stage]);

  const onAction = (kind: RlActionKind) => {
    switch (kind) {
      case "run_simulation":
        if (onStartRun) onStartRun(undefined, 1);
        else onGo?.("scenarios");
        break;
      case "copy_environment":
      case "change_way":
        go("agent");
        break;
      case "make_key":
      case "manage_keys":
        go("ready");
        break;
      case "add_credits":
        navigate(paths.dashboard.settings.billing);
        break;
      case "open_split":
        go("split");
        break;
      case "open_results":
      case "open_passing":
      case "open_task":
        go("results");
        break;
      case "add_scenarios":
      case "open_scenarios":
        onGo?.("scenarios");
        break;
      default:
    }
  };

  const suiteVersionId = locked?.suiteVersionId ?? data?.defaults?.suite?.id ?? null;
  // Commands that work today get real exam keys only once a lock fixes them;
  // a proposal the lock may not follow prints a placeholder instead.
  const examKeys = locked ? scenarios.filter((s) => sets[s.key] === "test").map((s) => s.key) : [];
  const envName = env.name || "this environment";
  const ctx: RlCtx = {
    env,
    envName,
    backed,
    canEdit,
    canUnlock: access.canUnlockVersion,
    scenarios,
    scenariosLoading: Boolean(backed && list.isLoading && !fallbackRows?.length),
    scenariosTotal: list.data?.total ?? scenarios.length,
    rules,
    dataEnv,
    fit,
    route,
    locked,
    staleLock,
    lastUnlocked,
    releaseChecks,
    versionsLoading: Boolean(backed && versions.isLoading),
    suiteVersionId,
    agentVersionLabel: data?.defaults?.agent?.label ?? null,
    agentVersionId: data?.defaults?.agent?.id ?? null,
    sets,
    setsSource: locked ? "live" : "sample",
    moved: preview3.data.moved,
    setsLoading: Boolean(locked && (trainPlan.isLoading || testPlan.isLoading)),
    runs,
    runsLoading: Boolean(runsQuery.isLoading),
    onStartRun,
    onGo,
    go,
    troubleshoot: setTroubleshootAt,
    onAction,
    cli: { envId: env.id, suiteVersionId, examKeys, rlBase: HOST_API },
    journey,
  };

  const input: HandoffInput = {
    envId: env.id,
    envName,
    route,
    apiKey: key.data?.apiKey ?? null,
    secretKey: key.data?.secretKey ?? null,
    host: HOST_API,
    suiteVersionId,
  };

  // Voice: one state for the whole tab, not a broken journey.
  if (fit.kind === "voice" || preview === "environment_not_chat") {
    return (
      <Box sx={{ p: 2, maxWidth: 1280 }} data-testid="train-with-rl">
        <EmptyState
          icon="solar:microphone-3-linear"
          title={RL_COPY.voiceTitle}
          description={RL_COPY.voiceBody}
          action={
            <Button size="small" variant="contained" color="primary" onClick={() => onAction("run_simulation")}>
              {RL_COPY.voiceAction}
            </Button>
          }
        />
      </Box>
    );
  }

  const needsBackend: RlStageId[] = ["agent", "split", "ready", "train"];
  const notBacked = (
    <Panel>
      <Stack direction="row" spacing={1.5} alignItems="center">
        <Typography sx={{ typography: "s1", color: "text.secondary", flex: 1 }}>{RL_COPY.notBacked}</Typography>
        <Button size="small" variant="outlined" color="inherit" onClick={() => onGo?.("overview")}>
          {RL_COPY.openOverview}
        </Button>
      </Stack>
    </Panel>
  );

  let body;
  if (!backed && needsBackend.includes(stage)) body = notBacked;
  else
    switch (stage) {
      case "try":
        body = <TryStage ctx={ctx} />;
        break;
      case "split":
        body = <SplitStage ctx={ctx} />;
        break;
      case "grading":
        body = <GradingStage ctx={ctx} />;
        break;
      case "ready":
        body = <ReadyStage ctx={ctx} />;
        break;
      case "train":
        body = <TrainStage ctx={ctx} input={input} />;
        break;
      case "report":
        body = <SendBackStage ctx={ctx} />;
        break;
      case "results":
        body = <ResultsStage ctx={ctx} />;
        break;
      case "exam":
        body = <ExamStage ctx={ctx} />;
        break;
      case "agent":
      default:
        body = <AgentStage ctx={ctx} />;
    }

  return (
    <Box sx={{ p: 2, maxWidth: 1280 }} data-testid="train-with-rl">
      <Stack spacing={2}>
        <Stack ref={top} spacing={1.25} sx={{ scrollMarginTop: 16 }}>
          <JourneyRail current={stage} done={done} onSelect={go} />
          <PrototypeBanner />
        </Stack>
        {body}
      </Stack>
      <TroubleshootDrawer stage={troubleshootAt} onClose={() => setTroubleshootAt(null)} />
    </Box>
  );
}
