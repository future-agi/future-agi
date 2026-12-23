import PropTypes from "prop-types";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Collapse,
  IconButton,
  Stack,
  Tooltip,
  Typography,
  Grid,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  containerImageRuntimeLabel,
  formatInspectDate,
  shortImageDigest,
} from "src/api/simulate-environments/containerImageWorlds";
import { getSurface } from "src/api/simulate-environments/_fixtures/surfaces";
import { contractFor } from "src/api/simulate-environments/_fixtures/contract";
import {
  AGENT_SUMMARY_COPY,
  CONNECTOR_LABEL,
  DIRECTION_LABEL,
  ENV_SHAPE,
  ENV_STATE_SHAPE,
  MODE_LABEL,
  OVERVIEW_COPY,
  SOURCE_LABEL,
  sourceLabel,
  worldTables,
} from "./overview.constants";
import {
  PARALLELISM_COPY,
  degradeReasonCopy,
} from "../../parallelism.constants";
import {
  BENCHMARK_COPY,
  humanizeCategoryLabel,
  isBenchmarkAwaitingAgent,
  isUnconnectedBenchmarkEnv,
} from "../../benchmarks/benchmarkCopy";
import SideDrawer from "../../components/SideDrawer";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { useReadyEnvironments } from "../../buildDrawer/readyEnvironments";
import ReadyEnvironmentPanel from "../../buildDrawer/starts/ReadyEnvironmentPanel";
import { READY_CONNECT_PARAM } from "../../buildDrawer/starts/ReadyAgentConnectSidebar";
import { worldItem } from "../../buildDrawer/starts/startItems";
import {
  AGENT_VERSIONS_PARAM,
  CONNECT_PARAM,
} from "../helpers/useWorkspaceTab";
import AgentVersionsPanel from "../agents/AgentVersionsPanel";
import ConnectAgentDrawer from "../agents/ConnectAgentDrawer";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import { GroupHeading, Fact } from "./OverviewPrimitives";
import AgentSummarySection from "./AgentSummarySection";
import {
  CountsSkeleton,
  FactSkeleton,
  MapSkeleton,
  UseCasesSkeleton,
  WorldSkeleton,
} from "./OverviewSkeletons";
import { isCodeSource } from "./agentLine";
import SourceReadCard from "./SourceReadCard";
import SourceToSandboxMap from "./SourceToSandboxMap";
import NextStepsChecklist from "./NextStepsChecklist";
import StateSummary from "./StateSummary";
import BenchmarkReleaseCard from "./BenchmarkReleaseCard";
import LockedVersionCard from "./LockedVersionCard";
import rlNotReadyReason from "../rl/rlNotReadyReason";
import { UseCasesCard, AmendmentsCard } from "./OverviewCards";
import { DependsOnCard, SeededDataCard, StartingDataCard } from "./WorldCards";
import ConnectOnlyWorld from "../world/ConnectOnlyWorld";
import {
  hasNoWorld,
  isConnectOnly,
  worldTablesOf,
} from "../world/world.constants";
import useApprovedDesign from "./useApprovedDesign";

/**
 * What this environment is.
 *
 * The page answers three questions in order: what the agent is (its
 * capabilities), what world it acts on, and what decides whether it did well.
 * The facts that used to sit in a tall right-hand card are a strip under the
 * title instead — they are labels, not content.
 *
 * Non-twin path only — the twin-backed sections are not ported. The
 * getting-started checklist (envs with no agent and no derived world yet) and the
 * source-to-sandbox map (envs with a derived world) render at the designer's
 * positions. An unlocked env's "Manage versions" opens its agent versions in a
 * side drawer overlaid on this tab (the user never leaves Overview); a locked
 * template env keeps "Fork to edit" instead.
 */
const BENCHMARK_DRAWER_WIDTH = { xs: "100vw", md: 960 };

// Map a real §6 contract.dependency ({name, kind, what, used_by}) to the shape
// DependsOnCard renders ({name, kind, provides, usedBy}).
const dependsFromContract = (dependencies) =>
  (Array.isArray(dependencies) ? dependencies : []).map((d) => ({
    name: d?.name,
    kind: d?.kind,
    provides: d?.what,
    usedBy: d?.used_by || [],
  }));

function findBenchmarkWorld(worlds, release) {
  if (!release || !Array.isArray(worlds) || !worlds.length) return null;
  return (
    (release.environmentReleaseId &&
      worlds.find(
        (w) =>
          w.id === release.environmentReleaseId ||
          w.benchmarkRelease?.environmentReleaseId ===
            release.environmentReleaseId,
      )) ||
    (release.environmentReleaseDigest &&
      worlds.find(
        (w) =>
          w.digest === release.environmentReleaseDigest ||
          w.benchmarkRelease?.environmentReleaseDigest ===
            release.environmentReleaseDigest,
      )) ||
    (release.suiteReleaseId &&
      worlds.find(
        (w) =>
          w.suite?.id === release.suiteReleaseId ||
          w.release?.suites?.some((s) => s.id === release.suiteReleaseId) ||
          w.benchmarkRelease?.suiteReleaseId === release.suiteReleaseId,
      )) ||
    (release.releaseId &&
      worlds.find(
        (w) =>
          w.releaseName === release.releaseId ||
          w.benchmarkRelease?.releaseId === release.releaseId,
      )) ||
    null
  );
}

// Mounted only while the benchmark drawer is open so releases are fetched lazily
// and OverviewPanel stays safe for non-benchmark callers without a QueryClient.
function BenchmarkUseAgentDrawerBody({
  release,
  environmentId = null,
  onBusyChange,
}) {
  const { worlds, isLoading, error, refetch } = useReadyEnvironments({
    enabled: true,
  });
  const world = useMemo(() => {
    const matched = findBenchmarkWorld(worlds, release);
    if (!matched) return null;
    const matchedSuite =
      (release.suiteReleaseId &&
        matched.release?.suites?.find(
          (s) => s.id === release.suiteReleaseId,
        )) ||
      matched.suite;
    return {
      ...matched,
      suite: matchedSuite,
      scenarioCount: matchedSuite?.scenario_count ?? matched.scenarioCount,
      lock: matchedSuite?.lock || null,
      benchmarkRelease: matched.benchmarkRelease
        ? { ...matched.benchmarkRelease, ...release }
        : release,
    };
  }, [worlds, release]);

  if (isLoading) {
    return <ContentSkeleton rows={4} label="Loading benchmark release" />;
  }
  if (error) {
    return (
      <Alert
        severity="error"
        action={
          <Button variant="outlined" size="small" color="inherit" onClick={() => refetch()}>
            Retry
          </Button>
        }
      >
        {`Couldn't load this benchmark release: ${errorMessage(error)}`}
      </Alert>
    );
  }
  if (!world) {
    return (
      <Alert
        severity="warning"
        action={
          <Button variant="outlined" size="small" color="inherit" onClick={() => refetch()}>
            Retry
          </Button>
        }
      >
        This locked benchmark release isn&apos;t available to attach an agent
        yet. Try again in a moment.
      </Alert>
    );
  }
  return (
    <ReadyEnvironmentPanel
      key={`${world.id}:${world.suite?.id || ""}:start`}
      item={worldItem(world, "start")}
      environmentId={environmentId}
      onBusyChange={onBusyChange}
    />
  );
}
BenchmarkUseAgentDrawerBody.propTypes = {
  release: PropTypes.object.isRequired,
  environmentId: PropTypes.string,
  onBusyChange: PropTypes.func,
};

export default function OverviewPanel({
  env: builtEnv,
  envState,
  onGo,
  onReinspectImage,
  agentConnected,
  locked = false,
  buildMode,
  counts: builtCounts,
  backedWorld,
  waits = {},
}) {
  const { env, fromDesign: fromReview } = useApprovedDesign(builtEnv);
  const counts = fromReview
    ? { ...builtCounts, hardRules: env.rules.length }
    : builtCounts;
  const { canEdit } = useSimulationAccess();
  const [agentDrawerOpen, setAgentDrawerOpen] = useState(false);
  const [connectOpen, setConnectOpen] = useState(false);
  const [useAgentOpen, setUseAgentOpen] = useState(false);
  const [useAgentBusy, setUseAgentBusy] = useState(false);
  const reduce = usePrefersReducedMotion();
  const prevEnvIdRef = useRef(env?.id);
  useEffect(() => {
    if (prevEnvIdRef.current === env?.id) return;
    prevEnvIdRef.current = env?.id;
    setUseAgentOpen(false);
    setUseAgentBusy(false);
  }, [env?.id]);
  const benchmarkRelease = env.benchmarkRelease || null;
  const benchmarkLocked = Boolean(benchmarkRelease?.isLocked);
  const isSyntheticBenchmarkRunner = isUnconnectedBenchmarkEnv(env);
  const benchmarkAwaitingAgent = isBenchmarkAwaitingAgent(env);
  const canUseBenchmarkWithAgent = Boolean(
    benchmarkAwaitingAgent &&
      (benchmarkRelease?.environmentReleaseId ||
        benchmarkRelease?.environmentReleaseDigest ||
        benchmarkRelease?.suiteReleaseId ||
        benchmarkRelease?.releaseId),
  );
  // An environment built from a design connects its agent once it's saved:
  // the browser-only design stub, or one the builder made on the server.
  const design = env.designBuild;
  const fromDesign = Boolean(design || env.fromDesign);
  // Only one the builder made on the server can take an agent.
  const canConnect = Boolean(env.fromDesign) && !env.testSubject;
  // Also open while the URL asks for it, so it opens on a mounted Overview too.
  const [params, setParams] = useSearchParams();
  const agentDrawerShown =
    agentDrawerOpen || params.get(AGENT_VERSIONS_PARAM) === "open";
  const closeAgentDrawer = () => {
    setAgentDrawerOpen(false);
    if (!params.has(AGENT_VERSIONS_PARAM)) return;
    const next = new URLSearchParams(params);
    next.delete(AGENT_VERSIONS_PARAM);
    setParams(next, { replace: true });
  };
  const connectShown = connectOpen || params.has(CONNECT_PARAM);
  const closeConnect = () => {
    setConnectOpen(false);
    if (!params.has(CONNECT_PARAM)) return;
    const next = new URLSearchParams(params);
    next.delete(CONNECT_PARAM);
    next.delete("github");
    setParams(next, { replace: true });
  };
  const hasReadyConnectParam = params.has(READY_CONNECT_PARAM);
  useEffect(() => {
    if (canUseBenchmarkWithAgent && hasReadyConnectParam) {
      setUseAgentOpen(true);
    }
  }, [canUseBenchmarkWithAgent, hasReadyConnectParam]);
  const useAgentShown =
    canUseBenchmarkWithAgent && (useAgentOpen || hasReadyConnectParam);
  const closeUseAgent = () => {
    if (useAgentBusy) return;
    setUseAgentOpen(false);
    if (!params.has(READY_CONNECT_PARAM)) return;
    const next = new URLSearchParams(params);
    next.delete(READY_CONNECT_PARAM);
    next.delete("github");
    setParams(next, { replace: true });
  };
  // Agent versions are managed on real data, so only while versioning is on.
  // Locked public benchmarks running the synthetic benchmark runner (or while
  // source hasn't landed yet) expose "Use with my agent" instead of version
  // management; once a real user agent is composed onto the benchmark, full
  // agent version controls stay enabled.
  const canManageVersions =
    !locked &&
    !design &&
    !benchmarkAwaitingAgent &&
    Boolean(env.versioning?.enabled);
  const surface = getSurface(env.surface);
  const contract = contractFor(env);
  const connector = env.connector || envState?.agent?.typeId;
  const connectorLabel = connector
    ? CONNECTOR_LABEL[connector] || connector
    : null;

  const parallelism = env.parallelism;
  const degradeReasons = parallelism?.degrade_reasons || [];
  const containerImage = env.containerImage || null;
  const imageInspectedDate = containerImage?.inspectedAt
    ? formatInspectDate(containerImage.inspectedAt)
    : null;
  const imageRuntimeLabel = containerImage?.runtime
    ? containerImageRuntimeLabel(containerImage.runtime)
    : null;
  const suppliedArtifactsLabel = (() => {
    const src = containerImage?.artifactSources;
    if (!src) return null;
    const parts = [];
    if (src.tables === "supplied") parts.push("Tables");
    if (src.tools === "supplied") parts.push("Tools");
    return parts.length > 0 ? `${parts.join(" & ")} (supplied)` : null;
  })();

  const seeded = Boolean(backedWorld) && worldTables(env).length > 0;
  const startingData =
    Boolean(backedWorld) && !isConnectOnly(env) && env.baseEnvironment != null;
  // Each starting-data table's typed columns, as the World tab reads them.
  // Memoized: the grid re-indexes its rows whenever these change.
  const tableColumns = useMemo(
    () =>
      Object.fromEntries(
        worldTablesOf(env).map((table) => [table.name, table.fields]),
      ),
    [env],
  );

  const amendments =
    (backedWorld
      ? backedWorld.amendments
      : env.amendments ?? contract.amendments) || [];
  const showAmendments = !buildMode && amendments.length > 0;
  const useCaseCount = (env.useCases || []).length;
  const scenarioTotal = counts?.scenarios;
  const scenarioPacks =
    useCaseCount && scenarioTotal != null
      ? benchmarkLocked
        ? `${useCaseCount} ${useCaseCount === 1 ? "pack" : "packs"} · ${scenarioTotal} ${scenarioTotal === 1 ? "task" : "tasks"}`
        : OVERVIEW_COPY.scenarioPacks(useCaseCount, scenarioTotal)
      : null;
  const overviewSourceLabel = benchmarkLocked
    ? SOURCE_LABEL.public_benchmark
    : sourceLabel(env.source);

  const useCases = backedWorld
    ? env.useCases ?? []
    : env.useCases ?? contract.useCases;
  const hasUseCases = (useCases?.length || 0) > 0;
  const showUseCases = Boolean(waits.contract) || hasUseCases;

  const noWorld = Boolean(backedWorld) && hasNoWorld(env);
  const worldKnown = !waits.world;
  const dependsOn = backedWorld
    ? dependsFromContract(backedWorld.dependencies)
    : contract.dependsOn || [];
  const runtimeDependsOn = backedWorld
    ? dependsFromContract(backedWorld.runtimeDependencies)
    : [];
  const hasDepends = dependsOn.length + runtimeDependsOn.length > 0;
  const tablesCard =
    seeded || !startingData ? (
      worldTables(env).length > 0 ? (
        <SeededDataCard env={env} />
      ) : null
    ) : (
      <StartingDataCard
        baseEnvironment={env.baseEnvironment}
        tableColumns={tableColumns}
      />
    );
  const hasWorldCards = Boolean(tablesCard) || hasDepends;
  const showWorld = !worldKnown || noWorld || hasWorldCards;
  const showWorldKind =
    worldKnown && Boolean(backedWorld) && !noWorld && hasWorldCards;

  const hasDerivedWorld =
    (env.rules?.length || 0) > 0 ||
    (counts?.scenarios ?? (envState?.scenarios?.length || 0)) > 0 ||
    (env.tools?.length || 0) > 0;

  return (
    <Box sx={{ p: 2 }}>
      {/* Getting-started checklist for envs that haven't been seeded yet. A
          scratch env arrives carrying a derived world, so the same checklist
          would render every step pre-complete — skip it there. A design's
          environment only has the agent left to connect. It leads the tab so
          it's seen on landing. */}
      <Collapse
        in={fromDesign ? !env.testSubject : !agentConnected && !hasDerivedWorld}
        timeout={reduce ? 0 : undefined}
        unmountOnExit
      >
        <NextStepsChecklist
          env={env}
          envState={envState}
          onGo={onGo}
          scenarioCount={counts?.scenarios}
          connect={
            canConnect ? { onClick: () => setConnectOpen(true) } : undefined
          }
        />
      </Collapse>
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ sm: "flex-start" }}
        spacing={2}
      >
        <OverflowTooltip
          title={
            isSyntheticBenchmarkRunner
              ? BENCHMARK_COPY.unconnectedDescription
              : env.description || ""
          }
        >
          <Typography
            noWrap
            sx={{
              typography: "s1",
              color: "text.secondary",
              minWidth: 0,
              flex: 1,
            }}
          >
            {isSyntheticBenchmarkRunner
              ? BENCHMARK_COPY.unconnectedDescription
              : env.description}
          </Typography>
        </OverflowTooltip>
      </Stack>

      {/* Labels, not content — a strip rather than a column of its own. */}
      <Stack
        direction="row"
        flexWrap="wrap"
        divider={<Box sx={{ width: "1px", bgcolor: "divider", mx: 2 }} />}
        sx={{
          my: 2,
          py: 1.25,
          px: 2,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
          rowGap: 1,
        }}
      >
        <Fact
          label={OVERVIEW_COPY.facts.channel}
          value={
            !surface && waits.contract && !waits.contract.stopped ? (
              <FactSkeleton />
            ) : (
              surface?.label ?? (fromDesign ? "Not decided yet" : "-")
            )
          }
        />
        {connectorLabel &&
          !isCodeSource(env.source) &&
          !isSyntheticBenchmarkRunner && (
            <Fact
              label={OVERVIEW_COPY.facts.connector}
              value={connectorLabel}
            />
          )}
        {/* Domain, direction, source and mode are real §6 fields; a client-only
            env (template, fork) carries sample values for them, so they show
            for a backed env only. */}
        {backedWorld && env.domain ? (
          <Fact
            label={OVERVIEW_COPY.facts.domain}
            value={
              env.benchmarkRelease
                ? humanizeCategoryLabel(env.domain)
                : env.domain
            }
          />
        ) : null}
        {/* A call has a direction; a chat doesn't, whatever the contract says. */}
        {backedWorld && surface?.id === "voice" && env.callDirection ? (
          <Fact
            label={OVERVIEW_COPY.facts.direction}
            value={DIRECTION_LABEL[env.callDirection] || env.callDirection}
          />
        ) : null}
        {backedWorld && overviewSourceLabel ? (
          <Fact
            label={OVERVIEW_COPY.facts.source}
            value={overviewSourceLabel}
          />
        ) : null}
        {backedWorld && env.agentMode ? (
          <Fact
            label={OVERVIEW_COPY.facts.mode}
            value={MODE_LABEL[env.agentMode] || env.agentMode}
          />
        ) : null}
        {backedWorld && scenarioPacks ? (
          <Fact
            label={
              benchmarkLocked ? "Task packs" : OVERVIEW_COPY.facts.scenarioPacks
            }
            value={scenarioPacks}
          />
        ) : null}
        {parallelism?.requested ? (
          <Fact
            label={PARALLELISM_COPY.fact}
            value={PARALLELISM_COPY.factValue(parallelism)}
          />
        ) : null}
        {containerImage?.digest ? (
          <Fact
            label={OVERVIEW_COPY.facts.imageDigest}
            value={shortImageDigest(containerImage.digest)}
            tooltip={containerImage.imageRef || containerImage.digest}
            mono
          />
        ) : null}
        {imageInspectedDate ? (
          <Fact
            label={OVERVIEW_COPY.facts.inspected}
            value={imageInspectedDate}
          />
        ) : null}
        {imageRuntimeLabel ? (
          <Fact label={OVERVIEW_COPY.facts.runtime} value={imageRuntimeLabel} />
        ) : null}
        {suppliedArtifactsLabel ? (
          <Fact
            label={OVERVIEW_COPY.facts.suppliedArtifacts}
            value={suppliedArtifactsLabel}
          />
        ) : null}
        {containerImage && onReinspectImage ? (
          <Box sx={{ display: "flex", alignItems: "center", ml: "auto" }}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => onReinspectImage(containerImage, env)}
              startIcon={<Iconify icon="solar:refresh-linear" width={13} />}
              sx={{
                color: "text.secondary",
                minWidth: 0,
              }}
            >
              {OVERVIEW_COPY.facts.reinspectImage}
            </Button>
          </Box>
        ) : null}
      </Stack>

      {degradeReasons.length > 0 && (
        <Box
          sx={{
            mb: 2,
            py: 1.25,
            px: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.neutral",
          }}
        >
          <Typography sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}>
            {PARALLELISM_COPY.degradedTitle(
              parallelism.effective,
              parallelism.requested,
            )}
          </Typography>
          {degradeReasons.map((reason) => (
            <Typography
              key={reason}
              sx={{ typography: "s1", color: "text.secondary", mt: 0.5 }}
            >
              {degradeReasonCopy(reason, parallelism.effective)}
            </Typography>
          ))}
        </Box>
      )}

      <AgentSummarySection
        subject={isSyntheticBenchmarkRunner ? null : env.testSubject}
        source={env.source}
        connector={isSyntheticBenchmarkRunner ? null : connector}
        policy={env.agentPolicy}
        noWorld={worldKnown ? noWorld : null}
        systemPrompt={isSyntheticBenchmarkRunner ? null : env.systemPrompt}
        systemPromptOrigin={
          isSyntheticBenchmarkRunner ? null : env.systemPromptOrigin
        }
        unconnectedBody={
          isSyntheticBenchmarkRunner
            ? BENCHMARK_COPY.unconnectedAgentBody
            : undefined
        }
        onConnectAgent={
          isSyntheticBenchmarkRunner && canUseBenchmarkWithAgent
            ? () => setUseAgentOpen(true)
            : undefined
        }
        connectActionLabel={BENCHMARK_COPY.connectAgentCta}
        connectDisabled={!canEdit}
        connectTooltip={!canEdit ? BENCHMARK_COPY.viewerConnect : undefined}
        onManageVersions={
          canManageVersions ? () => setAgentDrawerOpen(true) : undefined
        }
      />

      {/* State-of-the-env summary tiles + latest run — the "how's this env doing
          right now?" answer. Each tile jumps to the tab it summarises. For a
          backed env the numbers come from §6 (summaryCounts). */}
      {waits.scenarios ? (
        <CountsSkeleton wait={waits.scenarios} />
      ) : (
        <StateSummary
          env={env}
          envState={envState}
          counts={counts}
          onGo={onGo}
        />
      )}

      {/* Locked public benchmark release card (T26, Screen 8): shows frozen
          release metadata and explicit Test-only / RL state. */}
      {env.benchmarkRelease && (
        <BenchmarkReleaseCard release={env.benchmarkRelease} />
      )}

      {/* The locked-version card: lock the default versions so scores on
          them stay comparable. Real data only, so only while versioning is
          on, and not while the environment builds (Vel's placement: after
          the summary). Skipped for locked public benchmarks whose release is
          already immutable. */}
      {canManageVersions && !buildMode && !env.benchmarkRelease?.isLocked && (
        <LockedVersionCard
          envId={env.id}
          onGo={onGo}
          // a ready-made release keeps its own RL row on BenchmarkReleaseCard
          rlRow={!env.benchmarkRelease}
          rlBlockedReason={rlNotReadyReason(env.buildStatus)}
        />
      )}

      <GroupHeading>{OVERVIEW_COPY.capabilities}</GroupHeading>

      {waits.world ? (
        <MapSkeleton wait={waits.world} />
      ) : backedWorld ? (
        <SourceToSandboxMap
          env={env}
          envState={envState}
          stores={env.stores || []}
          backed
        />
      ) : (
        <SourceReadCard tools={env.tools} rules={env.rules} />
      )}

      {(showUseCases || showAmendments) && (
        <Grid container spacing={2} alignItems="flex-start" sx={{ mb: 3 }}>
          {showUseCases && (
            <Grid item xs={12} md={showAmendments ? 7 : 12}>
              {waits.contract ? (
                <UseCasesSkeleton wait={waits.contract} />
              ) : (
                <UseCasesCard useCases={useCases} />
              )}
            </Grid>
          )}
          {showAmendments && (
            <Grid item xs={12} md={showUseCases ? 5 : 12}>
              <AmendmentsCard amendments={amendments} />
            </Grid>
          )}
        </Grid>
      )}

      {showWorld && <GroupHeading>{OVERVIEW_COPY.world}</GroupHeading>}
      {showWorldKind && (
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ px: 0.5, mb: 2 }}
        >
          <Iconify
            icon="solar:lock-keyhole-minimalistic-linear"
            width={13}
            sx={{ color: "text.tertiary", flexShrink: 0 }}
          />
          <Typography
            sx={{ typography: "s2", color: "text.secondary", minWidth: 0 }}
          >
            <Box
              component="span"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              {OVERVIEW_COPY.worldKind.label}
            </Box>
            {OVERVIEW_COPY.worldKind.short}
          </Typography>
          <Tooltip arrow title={OVERVIEW_COPY.worldKind.tip}>
            <Box
              component="span"
              sx={{ display: "inline-flex", flexShrink: 0 }}
            >
              <Iconify
                icon="solar:info-circle-linear"
                width={13}
                sx={{ color: "text.disabled" }}
              />
            </Box>
          </Tooltip>
        </Stack>
      )}
      {waits.world ? (
        <WorldSkeleton wait={waits.world} />
      ) : noWorld ? (
        <Stack spacing={2} sx={{ mb: 3 }}>
          <ConnectOnlyWorld env={env} bare />
          <DependsOnCard
            dependsOn={dependsOn}
            runtimeDependsOn={runtimeDependsOn}
          />
          {startingData && (
            <StartingDataCard
              baseEnvironment={env.baseEnvironment}
              tableColumns={tableColumns}
            />
          )}
        </Stack>
      ) : (
        hasWorldCards && (
          <Grid container spacing={2} alignItems="flex-start" sx={{ mb: 3 }}>
            {tablesCard && (
              <Grid item xs={12} md={hasDepends ? 7 : 12}>
                {tablesCard}
              </Grid>
            )}
            {hasDepends && (
              <Grid item xs={12} md={tablesCard ? 5 : 12}>
                <DependsOnCard
                  dependsOn={dependsOn}
                  runtimeDependsOn={runtimeDependsOn}
                />
              </Grid>
            )}
            {seeded && startingData && (
              <Grid item xs={12}>
                <StartingDataCard
                  baseEnvironment={env.baseEnvironment}
                  tableColumns={tableColumns}
                  title={OVERVIEW_COPY.startingTitle}
                />
              </Grid>
            )}
          </Grid>
        )
      )}

      {env.fromDesign && (
        <ConnectAgentDrawer
          open={connectShown && canConnect}
          env={env}
          resumeWay={params.get(CONNECT_PARAM)}
          onClose={closeConnect}
        />
      )}

      {canUseBenchmarkWithAgent && (
        <SideDrawer
          open={useAgentShown}
          onClose={closeUseAgent}
          width={BENCHMARK_DRAWER_WIDTH}
          hideClose
        >
          <Box
            sx={{
              height: "100%",
              display: "flex",
              flexDirection: "column",
              minHeight: 0,
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{
                px: 2.5,
                py: 1.75,
                borderBottom: "1px solid",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              <Box flex={1} minWidth={0}>
                <Typography
                  component="h2"
                  noWrap
                  sx={{ typography: "m2", fontWeight: "fontWeightSemiBold" }}
                >
                  {benchmarkRelease.benchmarkName ||
                    env.name ||
                    "Benchmark release"}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s2", color: "text.secondary", mt: 0.25 }}
                >
                  {benchmarkRelease.releaseId
                    ? `Public benchmark · ${benchmarkRelease.releaseId}`
                    : "Public benchmark"}
                </Typography>
              </Box>
              <IconButton
                aria-label="Close"
                size="small"
                disabled={useAgentBusy}
                onClick={closeUseAgent}
                sx={{ color: "text.secondary", flexShrink: 0 }}
              >
                <Iconify icon="solar:close-linear" width={16} />
              </IconButton>
            </Stack>
            <Box
              sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2.5, py: 2 }}
            >
              {useAgentShown && (
                <BenchmarkUseAgentDrawerBody
                  release={benchmarkRelease}
                  environmentId={env?.fromDesign ? env.id : null}
                  onBusyChange={setUseAgentBusy}
                />
              )}
            </Box>
          </Box>
        </SideDrawer>
      )}

      {/* Agent version-management drawer, overlaid on Overview so the user
          never leaves the tab. Not kept mounted while closed. */}
      {canManageVersions && (
        <SideDrawer
          open={agentDrawerShown}
          onClose={closeAgentDrawer}
          width={{ xs: "100%", sm: 720, md: 880 }}
        >
          <Stack sx={{ height: "100%", minHeight: 0 }}>
            <Stack
              direction="row"
              alignItems="center"
              spacing={1.5}
              sx={{
                px: 3,
                py: 1.5,
                pr: 6,
                borderBottom: "1px solid",
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              <Iconify
                icon="solar:cpu-bolt-linear"
                width={16}
                sx={{ color: "text.secondary" }}
              />
              <Box flex={1} minWidth={0}>
                <Typography
                  component="h2"
                  sx={{ typography: "m1", fontWeight: "fontWeightMedium" }}
                >
                  {AGENT_SUMMARY_COPY.label}
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                  {OVERVIEW_COPY.manageVersionsSubtitle}
                </Typography>
              </Box>
            </Stack>
            <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
              <AgentVersionsPanel env={env} />
            </Box>
          </Stack>
        </SideDrawer>
      )}
    </Box>
  );
}

OverviewPanel.propTypes = {
  waits: PropTypes.objectOf(PropTypes.object),
  env: ENV_SHAPE.isRequired,
  envState: ENV_STATE_SHAPE,
  onGo: PropTypes.func,
  onReinspectImage: PropTypes.func,
  agentConnected: PropTypes.bool,
  locked: PropTypes.bool,
  buildMode: PropTypes.bool,
  // Real §6 summary counts for a backed env (from EnvironmentWorkspace); the
  // client-store fallback in StateSummary covers non-backed envs.
  counts: PropTypes.object,
  // The newest run from the executions list, for the latest-run card.
  // Real §6 world content for a backed env: { stores, amendments, dependencies }.
  // Undefined for a non-backed env (keeps the client/fixture source).
  backedWorld: PropTypes.shape({
    stores: PropTypes.array,
    amendments: PropTypes.array,
    dependencies: PropTypes.array,
    runtimeDependencies: PropTypes.array,
  }),
};
