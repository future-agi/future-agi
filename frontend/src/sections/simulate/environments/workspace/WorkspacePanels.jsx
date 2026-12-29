import PropTypes from "prop-types";
import { useEffect, useId, useState } from "react";
import { Alert, Box, IconButton, Stack, Tab, Typography } from "@mui/material";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import Iconify from "src/components/iconify";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import { resolveContainerImageWorldsEnabled } from "src/config-global";
import { paths } from "src/routes/paths";
import { BUILD_PARAM } from "../buildDrawer/buildDraft";
import { useEnvironmentRuns } from "src/api/simulate-environments/runs";
import { useEnvironmentFixRuns } from "src/api/simulate-environments/fixRuns";
import {
  unsavedScenarioCount,
  useDrafts,
} from "src/api/simulate-environments/versions";
import { useRlAccess } from "src/api/rl-training/rlAccess";
import { useTrainingRuns } from "src/api/rl-training/trainingRuns";
import { useEarlierLocks } from "src/api/rl-training/support";
import OverviewPanel from "./overview/OverviewPanel";
import RlContractPanel from "./contract/RlContractPanel";
import WorldPanel from "./world/WorldPanel";
import ActorsTab from "./actors/ActorsTab";
import ScenariosStep from "./scenarios/ScenariosStep";
import EvalsStep from "./evals/EvalsStep";
import RunsSummary from "./runs/summary/RunsSummary";
import SettingsPanel from "./settings/SettingsPanel";
import VersionsPanel from "./versions/VersionsPanel";
import ImprovementsPanel from "./improvements/ImprovementsPanel";
import WorkspaceTabLabel from "./WorkspaceTabLabel";
import CompositionPanel from "./composition/CompositionPanel";
import RlTrainingView from "./rl/RlTrainingView";
import RlTrainingTabBar from "./rl/RlTrainingTabBar";
import { RL_COMPARE_PARAM, RL_RUN_PARAM } from "./rl/rl.constants";
import SideDrawer from "../components/SideDrawer";
import { BUILD_STATUS } from "../myEnvironments.constants";
import BlockedHandoffAlert from "../evidence/BlockedHandoffAlert";
import {
  ADD_PARAM,
  HANDOFF_PARAMS,
  readHandoff,
} from "../evidence/sourcePanel";
import TabWaiting from "./TabWaiting";
import {
  TAB_UNAVAILABLE_COPY,
  WORKSPACE_COPY,
  WORKSPACE_SUB_TAB_LABEL,
  WORKSPACE_TAB_GROUPS,
  WORKSPACE_TABS,
} from "./workspace.constants";

// The shared rail + body switch. One instance serves the route workspace and
// the build page's in-place swap at 7/7, so it stays presentational: the active
// tab is controlled (`tab`/`onTabChange`), the setup gaps and item counts are
// passed in, and the only data it reads for itself is the Runs history (the live
// executions for a completed harness job — envState.runs is empty for those).
//
// The rail is the theme's own tabs, with no restyling. It lists the view groups
// (Overview · World · Scenarios · Evaluations · Runs · History); a group with
// more than one view lists them in a second row. Settings is a gear at the end
// that opens a drawer over whatever tab is open. The tabs carry no hover hints.
// Numeric counts are hidden while the builder streams — the parent passes
// `counts={null}` then. A deep-linked
// run detail is a full page (the workspace early-returns the Outlet), so the
// panels never host the run detail themselves.
function toWorldSlug(value) {
  const slug = String(value || "")
    .toLowerCase()
    .replace(/[^a-z0-9_]+/g, "_")
    .replace(/^[^a-z]+/, "")
    .replace(/_+/g, "_")
    .replace(/_+$/, "");
  return /^[a-z][a-z0-9_]*$/.test(slug) ? slug : undefined;
}

/**
 * @typedef {object} WorkspacePanelsEnv
 * @property {string} [agentType]
 * @property {string} [surface]
 * @property {{ runTestId?: string, testExecutionId?: string } | null} [platform]
 * @property {{ available?: boolean } | null} [upstreamUpdate]
 * @property {"edit" | "list" | null} [actorsTab]
 * @property {string} [adaptationJobId]
 */

/**
 * @typedef {object} WorkspacePanelsProps
 * @property {import("./shell/workspaceShell.types").WorkspaceEnv & WorkspacePanelsEnv} env
 * @property {import("./shell/workspaceShell.types").WorkspaceEnvState} envState
 * @property {import("./shell/workspaceShell.types").WorkspaceEnvState} [serverEnvState]
 * @property {(changes: object) => void} [patch]
 * @property {string} [tab]
 * @property {(tab: string, params?: Record<string, string>, options?: { replace?: boolean }) => void} onTabChange
 * @property {boolean} [locked]
 * @property {boolean} [backed]
 * @property {() => void} [onFork]
 * @property {boolean} [buildMode]
 * @property {Record<string, { id?: string, title?: string }[]>} [gapsByTab]
 * @property {{ scenarios?: number, evals?: number } | null} [counts]
 * @property {object | null} [overviewCounts]
 * @property {object | null} [overviewWorld]
 * @property {object | null} [graphData]
 * @property {(ids: string[] | undefined, trials: number, options?: object) => void} [onStartRun]
 * @property {boolean} [runDialogOpen]
 * @property {{ keys?: string[], exclude?: string[] } | null} [runPlan]
 * @property {boolean} [trialsInPlan]
 * @property {(keys?: string[], excluded?: string[]) => void} [onRunPlanKeysChange]
 * @property {boolean} [canRun]
 * @property {string} [runBlockedReason]
 * @property {{ send: import("./shell/workspaceShell.types").WorkspaceChat["send"], busy: boolean, live: boolean } | null} [contractChat]
 * @property {object[]} [contractScenarios]
 * @property {import("./shell/workspaceShell.types").TabWaits} [tabWaits]
 * @property {boolean} [rlTraining]
 */

/** @param {WorkspacePanelsProps} props */
export default function WorkspacePanels({
  env,
  // The client store as the workspace holds it — what every panel reads.
  envState,
  // The same state with a backed environment's real applied evals
  // (`evaluations.selected` off the environment detail) overlaid, exactly as
  // EnvironmentWorkspace already computes it for the tab badges and the setup
  // gaps. Every panel that counts or names applied evals reads this one, so
  // the tab badge and the Overview checklist agree with the Evaluations tab.
  // It defaults to `envState` for the build page, which has no backend detail
  // to overlay yet.
  serverEnvState = envState,
  patch,
  tab,
  onTabChange,
  locked = false,
  backed = false,
  onFork,
  buildMode = false,
  gapsByTab,
  counts,
  overviewCounts,
  overviewWorld,
  graphData,
  onStartRun,
  runDialogOpen = false,
  runPlan = null,
  trialsInPlan = false,
  onRunPlanKeysChange,
  canRun = false,
  runBlockedReason,
  contractChat = null,
  contractScenarios,
  tabWaits = {},
  rlTraining = false,
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const [blockedHandoff, setBlockedHandoff] = useState(null);
  const {
    runs = [],
    count: runCount,
    isLoading: runsLoading,
    error: runsError,
  } = useEnvironmentRuns(env, envState);

  // Editing an eval waits while any run is being graded. Only the newest page
  // of runs is read, and it polls while one is grading, so this clears itself.
  const grading = runs.some((run) => run.grading);

  // The runs list's total is what the Runs tab lists. The environment's own
  // count comes with the environment, so it stands in until the list loads;
  // it can run high once loaded, since a deleted run leaves its job behind.
  const historyUnknown = runCount == null && (runsLoading || !!runsError);
  const runsTotal = historyUnknown
    ? overviewCounts?.runs
    : runCount ?? runs.length;
  // A failed first read is not an empty history. Leave the requested tab open
  // so the user can retry there; a successful zero still hides the tab.
  const showRuns = runsTotal > 0 || (historyUnknown && tab === "runs");
  // Improvements appears once the environment has a fix, the same way Runs does.
  // A backed environment whose list failed to load keeps it, so the tab says why.
  const {
    count: fixCount,
    isLoading: fixesLoading,
    error: fixesError,
  } = useEnvironmentFixRuns(env?.id);
  // Scenarios waiting unsaved, beside the saved count on the tab and the Overview.
  const { data: drafts } = useDrafts(env?.id, {
    enabled: Boolean(env?.versioning?.enabled),
  });
  const unsavedScenarios = unsavedScenarioCount(drafts, counts?.scenarios);
  const showImprovements =
    fixCount > 0 ||
    (fixesLoading && tab === "improvements") ||
    (backed && !!fixesError);
  // Training runs appears once RL is in use here (locked, a trainer session came in, or an
  // earlier lock whose runs stay readable after Unlock), and stays for its own link while
  // those reads are in flight.
  const rlOn = rlTraining && env?.buildStatus === BUILD_STATUS.READY;
  const rlAccess = useRlAccess(env?.id, { enabled: rlOn });
  const rlInUse = Boolean(
    rlAccess.data?.locked || rlAccess.data?.sessions.length,
  );
  // Asked only when rl-access shows nothing: after Unlock it reports no lock and no sessions.
  const earlierLocks = useEarlierLocks(env?.id, {
    enabled: rlOn && Boolean(rlAccess.data) && !rlInUse,
  });
  const showRlTraining =
    rlOn &&
    (rlInUse ||
      Boolean(earlierLocks.data?.length) ||
      searchParams.has(RL_RUN_PARAM) ||
      searchParams.has(RL_COMPARE_PARAM) ||
      ((rlAccess.isLoading || rlAccess.isError || earlierLocks.isLoading) &&
        tab === "rl-training"));
  // The header's RL training button re-checks this read every 30s while a run is live.
  const rlLive = Boolean(
    rlAccess.data?.sessions.some((session) => session.status === "running"),
  );
  // Read only while the Runs group is open: its count shows nowhere else.
  const inRuns = WORKSPACE_TAB_GROUPS.find(
    (g) => g.id === "runs",
  ).children.includes(tab);
  const { data: rlRuns } = useTrainingRuns(env?.id, {
    enabled: showRlTraining && inRuns,
  });
  const [rlActions, setRlActions] = useState(null);
  // Versions appears while versioning is on or an upstream benchmark update is available.
  const showVersions = Boolean(
    env?.versioning?.enabled || env?.upstreamUpdate?.available,
  );
  // Alignment exists only on a composition: a released environment bound to the agent.
  const isBenchmark = Boolean(env?.benchmarkRelease);
  const tabs = WORKSPACE_TABS.filter(
    (t) =>
      (t.id !== "runs" || showRuns) &&
      (t.id !== "improvements" || showImprovements) &&
      (t.id !== "rl-training" || showRlTraining) &&
      (t.id !== "versions" || showVersions) &&
      (t.id !== "actors" || Boolean(env?.actorsTab)) &&
      (t.id !== "composition" || Boolean(env?.composition)) &&
      // Settings opens in a drawer from the gear, never as the page body.
      t.id !== "settings",
  ).map((t) =>
    isBenchmark && t.id === "scenarios" ? { ...t, label: "Tasks" } : t,
  );

  // Default landing is the Overview, which is also the first tab in the rail.
  const current =
    tabs.find((t) => t.id === tab) || tabs.find((t) => t.id === "overview");

  const unavailable =
    tab && tab !== current.id ? TAB_UNAVAILABLE_COPY[tab] : null;

  const go = (tabId) => {
    if (!tabs.some((t) => t.id === tabId)) return;
    onTabChange(tabId);
  };

  // The rail's groups, each with the views it can show right now.
  const groups = WORKSPACE_TAB_GROUPS.map((g) => ({
    ...g,
    label: isBenchmark && g.id === "scenarios" ? "Tasks" : g.label,
    kids: g.children.map((id) => tabs.find((t) => t.id === id)).filter(Boolean),
  })).filter((g) => g.kids.length);
  const activeGroup =
    groups.find((g) => g.kids.some((t) => t.id === current.id)) || null;
  // Settings is a drawer over the open tab. An old ?tab=settings link opens it
  // over the Overview, so bookmarks still land on settings.
  const [settingsOpen, setSettingsOpen] = useState(tab === "settings");
  const settingsTitleId = useId();
  useEffect(() => {
    if (tab === "settings") setSettingsOpen(true);
  }, [tab]);
  const closeSettings = () => {
    setSettingsOpen(false);
    // Drop the old link's ?tab=settings in place, so neither a refresh nor
    // Back reopens it.
    if (tab === "settings") onTabChange("overview", {}, { replace: true });
  };
  // The second row shows when a group has more than one view, or when its only
  // view isn't the one it's named after (Runs holding just Epochs), so the page
  // always says which view is open.
  const showViews =
    activeGroup &&
    (activeGroup.kids.length > 1 || activeGroup.kids[0].id !== activeGroup.id);

  const openRun = (run) => {
    if (run.adaptationJobId) {
      navigate(
        paths.dashboard.simulate.environments.adaptation(run.adaptationJobId),
      );
      return;
    }
    const runTestId = env?.platform?.runTestId;
    if (!runTestId || !run?.executionId) return;
    navigate(
      paths.dashboard.simulate.environments.execution(
        env.id,
        runTestId,
        run.executionId,
      ),
    );
  };

  // The rest come from the injected client-state counts. A null `counts`
  // (builder still streaming) hides every numeric badge.
  const badgeCount = (badge) => {
    if (!counts) return null;
    if (badge === "runs") return runsTotal;
    if (badge === "improvements") return fixCount;
    if (badge === "rlRuns") return rlRuns?.namedCount ?? null;
    return counts[badge] ?? 0;
  };

  const buildLock =
    env?.buildStatus === BUILD_STATUS.BUILDING
      ? WORKSPACE_COPY.buildLock.building
      : env?.buildStatus === BUILD_STATUS.FAILED ||
          env?.buildStatus === BUILD_STATUS.NEEDS_INPUT
        ? WORKSPACE_COPY.buildLock.stopped
        : null;

  const waitingForScenariosHandoff =
    current.id === "scenarios" &&
    Boolean(tabWaits[current.id]) &&
    searchParams.has(ADD_PARAM);
  useEffect(() => {
    if (!waitingForScenariosHandoff || !env?.id) return;
    const handoff = readHandoff(searchParams, location.state);
    if (handoff) setBlockedHandoff({ envId: env.id, handoff });
    const next = new URLSearchParams(searchParams);
    HANDOFF_PARAMS.forEach((key) => next.delete(key));
    if (next.toString() !== searchParams.toString()) {
      setSearchParams(next, { replace: true });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [waitingForScenariosHandoff, env?.id]);
  const activeBlockedHandoff =
    blockedHandoff && env?.id && blockedHandoff.envId === env.id
      ? blockedHandoff.handoff
      : null;

  const handleReinspectImage = resolveContainerImageWorldsEnabled()
    ? (containerImage, currentEnv) => {
        const rawName =
          currentEnv?.composition?.environment?.at?.(-1)?.name ||
          currentEnv?.name ||
          "";
        const worldName = toWorldSlug(rawName);
        navigate(
          `${paths.dashboard.simulate.environments.root}?${BUILD_PARAM}=container-image`,
          {
            state: {
              initialContainerImage: {
                ...(worldName ? { worldName } : {}),
                ...(containerImage?.runtime
                  ? { runtime: containerImage.runtime }
                  : {}),
              },
            },
          },
        );
      }
    : undefined;

  const renderBody = () => {
    const wait = tabWaits[current.id];
    if (wait)
      return (
        // The same name the second row shows, e.g. Tools & data, not World & tools.
        <>
          {current.id === "scenarios" && activeBlockedHandoff ? (
            <Box sx={{ p: 2, pb: 0 }}>
              <BlockedHandoffAlert
                handoff={activeBlockedHandoff}
                buildStatus={env?.buildStatus}
                lockReason={buildLock}
                onOpenOverview={() => {
                  setBlockedHandoff(null);
                  go("overview");
                }}
                onDismiss={() => setBlockedHandoff(null)}
              />
            </Box>
          ) : null}
          <TabWaiting
            tabId={current.id}
            tabLabel={WORKSPACE_SUB_TAB_LABEL[current.id] || current.label}
            wait={wait}
          />
        </>
      );
    switch (current.id) {
      case "world":
        return (
          <WorldPanel
            env={env}
            envState={envState}
            graphData={graphData}
            chat={locked ? null : contractChat}
            locked={locked}
            backed={backed}
          />
        );
      case "contract":
        return (
          <RlContractPanel
            env={env}
            backed={backed}
            locked={locked}
            chat={contractChat}
            scenarios={
              contractScenarios ||
              serverEnvState?.scenarios ||
              envState?.scenarios ||
              []
            }
            coverageReady={!tabWaits.scenarios}
            onGo={go}
          />
        );
      case "actors":
        return <ActorsTab env={env} locked={locked} lockReason={buildLock} />;
      case "scenarios":
        return (
          <ScenariosStep
            env={env}
            envState={envState}
            locked={locked}
            lockReason={buildLock}
            onFork={onFork}
            onStartRun={onStartRun}
            runDialogOpen={runDialogOpen}
            runPlan={runPlan}
            trialsInPlan={trialsInPlan}
            onRunPlanKeysChange={onRunPlanKeysChange}
            canRun={canRun}
            runBlockedReason={runBlockedReason}
            onOpenOverview={() => go("overview")}
          />
        );
      case "evals":
        return (
          <EvalsStep
            env={env}
            envState={envState}
            patch={patch}
            onGo={go}
            locked={locked}
            backed={backed}
            grading={grading}
            onFork={onFork}
            scenarioCount={counts?.scenarios}
          />
        );
      case "runs":
        // The summary's eval columns come from the runs' own scores, so it
        // only needs the store for its scenario count.
        return (
          <RunsSummary
            key={env.id}
            env={env}
            envState={envState}
            scenarioCount={counts?.scenarios}
            onOpenRun={openRun}
            onGo={go}
          />
        );
      case "improvements":
        return <ImprovementsPanel env={env} />;
      case "rl-training":
        return (
          <RlTrainingView key={env.id} env={env} actionsSlot={rlActions} />
        );
      case "versions":
        return <VersionsPanel env={env} />;
      case "composition":
        return <CompositionPanel composition={env.composition} />;
      default:
        return (
          // The next-steps checklist's "Add evaluations" step and its CTA
          // count read `envState.evals`. On a backed env that set is the
          // server's, not the client store's, so the Overview gets the same
          // overlaid state the tab badge does — otherwise it can offer
          // "Add evaluations (0)" while the Evaluations tab lists eight.
          <OverviewPanel
            env={env}
            envState={serverEnvState}
            onGo={go}
            onReinspectImage={handleReinspectImage}
            agentConnected={!!envState?.agent}
            locked={locked}
            counts={overviewCounts && { ...overviewCounts, unsavedScenarios }}
            backedWorld={overviewWorld}
            onFork={onFork}
            buildMode={buildMode}
            waits={tabWaits}
          />
        );
    }
  };

  // One label for a group or a view. While the build writes them, a label is
  // greyed until its views land (bold while one is being written), and its
  // count and gap dot wait too.
  const tabLabel = (label, views, badge, small = false) => {
    const waits = views.map((t) => tabWaits[t.id]);
    const allWaiting = waits.every(Boolean);
    const writing = waits.some((w) => w?.now);
    const gaps = views.flatMap((t) =>
      tabWaits[t.id] ? [] : gapsByTab?.[t.id] || [],
    );
    return (
      <Box
        component="span"
        sx={
          allWaiting && writing
            ? { color: "text.primary", fontWeight: 500 }
            : allWaiting
              ? { color: "text.tertiary" }
              : undefined
        }
      >
        <WorkspaceTabLabel
          label={label}
          small={small}
          count={badge && !allWaiting ? badgeCount(badge) : null}
          unsaved={badge === "scenarios" ? unsavedScenarios : 0}
          gaps={gaps}
          live={small && rlLive && views[0].id === "rl-training"}
        />
      </Box>
    );
  };

  const viewTabs = showViews && (
    <SegmentedTabs
      value={current.id}
      onChange={(_, v) => onTabChange(v)}
      aria-label={`${activeGroup.label} views`}
    >
      {activeGroup.kids.map((t) => (
        <Tab
          key={t.id}
          value={t.id}
          label={tabLabel(
            WORKSPACE_SUB_TAB_LABEL[t.id] || t.label,
            [t],
            t.badge,
            true,
          )}
        />
      ))}
    </SegmentedTabs>
  );

  return (
    <Stack sx={{ height: "100%", minHeight: 0 }}>
      <Stack
        direction="row"
        alignItems="center"
        sx={{
          flexShrink: 0,
          borderBottom: "1px solid",
          borderColor: "divider",
          pr: 1.5,
        }}
      >
        <CustomTabs
          sx={{ boxShadow: "none", flex: 1, minWidth: 0 }}
          value={activeGroup?.id ?? false}
          onChange={(_, v) => {
            const group = groups.find((g) => g.id === v);
            if (!group) return;
            // Open the first view the build has written; while all of them
            // wait, the first one says what it's waiting for.
            const ready = group.kids.find((t) => !tabWaits[t.id]);
            onTabChange((ready || group.kids[0]).id);
          }}
          variant="scrollable"
          scrollButtons="auto"
          allowScrollButtonsMobile
        >
          {groups.map((g) => (
            <Tab
              key={g.id}
              value={g.id}
              disabled={
                Boolean(env.adaptationJobId) &&
                !g.kids.some((t) => t.id === "runs")
              }
              // A group whose views carry their own counts (Runs: Simulations,
              // Training runs) shows none itself; one view alone keeps it.
              label={tabLabel(
                g.label,
                g.kids,
                g.kids.some((kid) => kid.id === "rl-training") &&
                  g.kids.length > 1
                  ? null
                  : g.badge,
              )}
            />
          ))}
        </CustomTabs>
        <IconButton
          size="small"
          aria-label="Settings"
          disabled={Boolean(env.adaptationJobId)}
          aria-pressed={settingsOpen}
          onClick={() => setSettingsOpen(true)}
          sx={{
            flexShrink: 0,
            ml: 1,
            color: settingsOpen ? "text.primary" : "text.subtitle",
            bgcolor: settingsOpen ? "action.selected" : "transparent",
          }}
        >
          <Iconify icon="solar:settings-linear" width={14} />
        </IconButton>
      </Stack>

      {showViews && current.id !== "rl-training" && (
        <Box sx={{ flexShrink: 0, px: 2, pt: 1.5 }}>{viewTabs}</Box>
      )}
      {/* Training runs adds its line on this row, and a slot under it that its view fills. */}
      {showViews && current.id === "rl-training" && (
        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          sx={{
            flexShrink: 0,
            px: 2,
            pt: 1.5,
            columnGap: 2,
            rowGap: 1,
            minWidth: 0,
          }}
        >
          {viewTabs}
          <RlTrainingTabBar envId={env.id} />
          {/* The compare picker gets its own line under the tabs, right-aligned, as the design. */}
          <Box
            ref={setRlActions}
            sx={{
              flexBasis: "100%",
              display: "flex",
              justifyContent: "flex-end",
              "&:empty": { display: "none" },
            }}
          />
        </Stack>
      )}

      {unavailable && (
        <Alert
          severity="info"
          data-testid="tab-unavailable"
          sx={{ mx: 2, mt: 1.5, flexShrink: 0 }}
        >
          {unavailable}
        </Alert>
      )}
      <Box
        data-testid="workspace-panel-scroll"
        sx={{
          flex: 1,
          minWidth: 0,
          minHeight: 0,
          overflow: "auto",
          // Clear the fixed bottom-right floating assistant and launcher at scroll end.
          pb: 16,
        }}
      >
        {renderBody()}
      </Box>

      <SideDrawer open={settingsOpen} onClose={closeSettings} width={600}>
        <Stack
          role="dialog"
          aria-labelledby={settingsTitleId}
          sx={{ height: "100%", minHeight: 0 }}
        >
          <Box
            component="header"
            sx={{
              px: 2,
              py: 1.5,
              pr: 5,
              borderBottom: 1,
              borderColor: "divider",
            }}
          >
            <Typography id={settingsTitleId} variant="h6">
              Settings
            </Typography>
          </Box>
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto" }}>
            <SettingsPanel env={env} locked={locked} backed={backed} />
          </Box>
        </Stack>
      </SideDrawer>
    </Stack>
  );
}

const GAP_SHAPE = PropTypes.arrayOf(
  PropTypes.shape({ id: PropTypes.string, title: PropTypes.string }),
);

WorkspacePanels.propTypes = {
  env: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
    surface: PropTypes.string,
    composition: PropTypes.object,
    platform: PropTypes.shape({
      runTestId: PropTypes.string,
      testExecutionId: PropTypes.string,
    }),
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    upstreamUpdate: PropTypes.shape({ available: PropTypes.bool }),
    actorsTab: PropTypes.oneOf(["edit", "list"]),
    buildStatus: PropTypes.string,
    benchmarkRelease: PropTypes.object,
    adaptationJobId: PropTypes.string,
  }).isRequired,
  envState: PropTypes.shape({
    agent: PropTypes.shape({ name: PropTypes.string }),
    scenarios: PropTypes.arrayOf(PropTypes.shape({ id: PropTypes.string })),
    evals: PropTypes.arrayOf(
      PropTypes.oneOfType([
        PropTypes.string,
        PropTypes.shape({ id: PropTypes.string }),
      ]),
    ),
    runs: PropTypes.arrayOf(PropTypes.shape({ id: PropTypes.string })),
  }).isRequired,
  // Same shape as envState; on a backed env its `evals` are the environment
  // detail's selected entries (a catalogue entry plus `id` and `runnable`).
  serverEnvState: PropTypes.object,
  patch: PropTypes.func.isRequired,
  tab: PropTypes.string,
  onTabChange: PropTypes.func.isRequired,
  locked: PropTypes.bool,
  backed: PropTypes.bool,
  onFork: PropTypes.func,
  buildMode: PropTypes.bool,
  gapsByTab: PropTypes.objectOf(GAP_SHAPE),
  counts: PropTypes.shape({
    scenarios: PropTypes.number,
    evals: PropTypes.number,
  }),
  // The environment detail's real counts for the Overview summary tiles on a
  // backed env.
  overviewCounts: PropTypes.object,
  // Its real world content (stores/amendments/dependencies) for the Overview.
  overviewWorld: PropTypes.object,
  graphData: PropTypes.object,
  // Starts a run scoped to the scenario selection × trials — (ids, trials).
  onStartRun: PropTypes.func,
  runDialogOpen: PropTypes.bool,
  // The open run plan's scenario keys (undefined runs every scenario), kept in step with the scenarios table; null
  // while it is closed.
  // The open run plan's pick: only keys, or every scenario but exclude.
  runPlan: PropTypes.shape({
    keys: PropTypes.arrayOf(PropTypes.string),
    exclude: PropTypes.arrayOf(PropTypes.string),
  }),
  trialsInPlan: PropTypes.bool,
  onRunPlanKeysChange: PropTypes.func,
  // Whether the env is runnable; gates the scenarios selection-bar Run.
  canRun: PropTypes.bool,
  // Why Run is unavailable, for the Scenarios selection bar's disabled Run.
  runBlockedReason: PropTypes.string,
  tabWaits: PropTypes.objectOf(
    PropTypes.shape({
      phase: PropTypes.string.isRequired,
      now: PropTypes.bool,
      stopped: PropTypes.bool,
    }),
  ),
  contractChat: PropTypes.shape({
    send: PropTypes.func,
    busy: PropTypes.bool,
    live: PropTypes.bool,
  }),
  contractScenarios: PropTypes.arrayOf(PropTypes.object),
  // RL is on here (EnvironmentWorkspace's rlOn): the Training runs view may show.
  rlTraining: PropTypes.bool,
};
