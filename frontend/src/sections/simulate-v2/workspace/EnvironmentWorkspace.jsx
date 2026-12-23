import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { useParams, useNavigate, useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import { alpha } from "@mui/material/styles";
import PropTypes from "prop-types";
import {
  Box,
  Stack,
  Typography,
  Button,
  Tooltip,
  Tab,
  IconButton,
  Divider,
  Menu,
  MenuItem,
  Popover,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { CustomTabs, SegmentedTabs } from "src/components/tabs/tabs";
import { paths } from "src/routes/paths";
import { protoRunId } from "../_mock/executionAdapter";
import { runListCount } from "../_mock/runList";
import {
  scenariosFromDescription,
  scenariosFromScript,
} from "../_mock/scenarios";
import { scenarioPoolFor } from "../_mock/scenarioPool";
import {
  detectAddScenariosIntent,
  describedAsk,
} from "../_mock/addScenariosIntent";
import {
  stampNewBatch,
  unanswerableNote,
  rejectedNote,
} from "../_mock/addScenarios";
import { asProposal } from "../_mock/scenarioSources";
import {
  settleValidating,
  validateLeftMs,
  validatingOf,
  validatingSaveBlock,
} from "../_mock/validating";
import { currentUser } from "../_mock/scenarioProvenance";
import { importChatOf } from "../_mock/importReview";
import { getEnvironment } from "../_mock/environments";
import { getSurface } from "../_mock/surfaces";
import { BOOT_STEPS } from "../_mock/runStream";
import { useSimStore, useEnvState, useConnectedAgents } from "../store";
import {
  envAgentKey,
  agentIdOf,
  needsToolSafety,
  sourceKindOf,
} from "../_mock/agentRegistry";
import AgentFoundReview from "../agents/AgentFoundReview";
import ToolSafetyDialog from "../agents/ToolSafetyDialog";
import MakeCopyDialog from "./MakeCopyDialog";
import ReviewUpdateDialog from "./ReviewUpdateDialog";
import EnvVersionMenu from "./EnvVersionMenu";
import { catalogueOfEnv, releaseUpdateOf } from "../_mock/catalogue";
import {
  applyReleasePatch,
  releaseReviewOf,
  skipReleasePatch,
} from "../_mock/releaseUpdate";
import { agentRecordOf } from "../_mock/envCopy";
import {
  canSaveTemplate,
  carriedEnvState,
  freshTwin,
  templateOfEnv,
} from "../_mock/envTemplates";
import SaveTemplateDialog from "./SaveTemplateDialog";
import { foundValuesOf } from "../agents/foundFacts";
import { runPlanHref } from "../_mock/runPlanLink";
import {
  checkSavedPatch,
  checksConnection,
  checksFor,
  connectionSpecOf,
  inlineRepairPatch,
  runConnectionCheck,
} from "../_mock/connectionCheck";
import NextStepBanner from "./NextStepBanner";
import VersionBuildStrip, { VersionChangeNote } from "./VersionBuildStrip";
import { onFocusChat, openReviewChanges } from "./reviewChangesBus";
import { reviewCountsOf } from "../_mock/editReview";
import {
  changedTabsOf,
  FOLLOW_TAB,
  firstBuildOf,
  stepKindNow,
} from "../_mock/versionBuild";
import { schemaFor } from "../_mock/envInternals";
import {
  BUILD_STOP_CASES,
  buildStopOf,
  isBuildStopCase,
  isBuildStopped,
  resumedBuildOf,
  stoppedBuildOf,
  stoppedRunReason,
  stoppedStepOf,
} from "../_mock/buildStop";
import {
  addDesignOrgPatch,
  mergeDesignFiles,
  readDesignFiles,
  designIsEmpty,
  designSourcesPatch,
  designSourcesSummary,
} from "../_mock/designSources";
import DeleteEnvironmentDialog from "../environments/DeleteEnvironmentDialog";
import {
  setupGaps,
  runReadiness,
  gapMeter,
  gapCoverage,
} from "../_mock/setupGaps";
import { subscribeGapsInbox, openGapsInbox } from "../_mock/gapsInboxBus";
import { scenarioStepOf, versionCardOf } from "../_mock/versionCard";
import SideDrawer from "../components/SideDrawer";
import { atOnceOf } from "../run/atOnce";
import RunFromCodeDrawer from "./RunFromCodeDrawer";
import { managedOf, managedRepoOf } from "../_mock/envManaged";
import SetupGapsPanel from "./SetupGapsPanel";
import { runPlan } from "../_mock/proofs";
import { runScopeOf, scopeBreakdownOf } from "../_mock/runScope";
import { resolveEval, suggestedEvalsOf } from "../_mock/evals";
import { useAppliedEvals } from "./evals/useAppliedEvals";
import { runSizeOf, parallelOf } from "../_mock/runStream";
import IssueReturnBanner from "../errorFeed/IssueReturnBanner";
import {
  subscribeBuilderPrompt,
  subscribeBuilderSend,
  subscribeOpenBuilderChat,
} from "../_mock/builderPromptBus";
import {
  injectComposerScaffold,
  subscribeComposerScaffold,
} from "../_mock/composerScaffoldBus";
import {
  subscribeScenarioSelection,
  clearScenarioSelection,
  getScenarioSelection,
} from "../_mock/scenarioSelectionBus";
import { subscribeBuilderMode } from "../_mock/builderModeBus";
import {
  agentVersions,
  currentAgentVersion,
  currentEnvVersion,
  environmentVersions,
  scenariosInSet,
  pendingEnvChanges,
  saveEnvChangesPatch,
  envChangeLabel,
} from "../_mock/versions";
import { pendingCostOf } from "../_mock/envVersionKinds";
import { ConfirmDialog } from "src/components/custom-dialog";
import {
  defaultRunCap,
  estimateRunPlan,
  versionOptionsOf,
} from "../_mock/pricing";
import RunPlanDialog from "./RunPlanDialog";
import { useRoleGates } from "../_mock/previewRole";
import {
  teammateSaveOf,
  keepTheirsPatch,
  saveBothPatch,
} from "../_mock/teammateSave";
import SaveClashDialog from "./SaveClashDialog";
import { groupsOf as orgGroupsOf, groupRunPlanOf } from "../_mock/scenarioOrg";
import AttachmentsCard from "./data/AttachmentsCard";
import DataProposalCard from "./data/DataProposalCard";
import ActorsPanel from "./ActorsPanel";
import HistoryPage from "./HistoryPage";
import ImprovementSourcesList from "../improvements/ImprovementSourcesList";
import { envOf } from "../_mock/runGroup";
import { RUN_PLAN_PARAMS, runPlanRequestOf } from "../_mock/runPlanLink";
import { withPinnedWorld, worldToolsFor } from "../_mock/toolFit";
import {
  isBrowserAgent,
  proofKindOf,
  runModeSwitchOf,
  runDefaultsOf,
} from "../_mock/rsiModel";
import { allowedSitesOf } from "../_mock/browserAgents";
import { finishBuildPatch } from "../_mock/quickBuild";
import PrivateUpdateBanner from "./PrivateUpdateBanner";
import { privateUpdateOf } from "../_mock/envCopy";
import DesignReview from "../environments/DesignReview";
import { checksStateOf, isRlEnv, runChecksPatch } from "../_mock/release";
import { rlRunCountOf, rlRunningCountOf } from "../_mock/rlRuns";
import RlTrainingView from "./rl/RlTrainingView";
import { TextLink } from "./rl/RlParts";
import RlTrainingDrawer from "./rl/RlTrainingDrawer";
import useReleaseAutoSave from "./useReleaseAutoSave";
import { useRebuildForAgent } from "./useRebuildForAgent";
import SaveFirstRelease from "../environments/SaveFirstRelease";
import {
  applyScratchAnswer,
  designDetailPatch,
  designFromSourcesPatch,
  specificScenarioSeeds,
} from "../_mock/scratchDesign";
import { affectedScenarios, validateWorld } from "../_mock/buildPipeline";
import NeedsRepairStrip from "../environments/NeedsRepairStrip";
import { DESIGN_PARK_MS } from "../_mock/builder";
import { getBuilderMode } from "../_mock/builderModeBus";
import { envLabelOf } from "../_mock/envVersionKinds";
import { rulesOf } from "../_mock/envModel";
import {
  currentEnvSnapshot,
  snapshotNameOf,
  currentVersionName,
} from "../_mock/envSnapshot";
import { EmptyState } from "../components/primitives";
import { ProvisioningPanel } from "../components/loading";
import AssistantConsole from "../assistant/AssistantConsole";
import ChatAddProposals from "./scenarios/ChatAddProposals";
import BuilderFixResult from "../compat/BuilderFixResult";
import { builderPromptFor, builderStepsFor } from "../compat/BuilderFixChat";
import BuilderRail from "./BuilderRail";
import { readBuilderCollapsed, writeBuilderCollapsed } from "./builderCollapse";
import OverviewPanel from "./OverviewPanel";
import ScenariosStep from "./ScenariosStep";
import EvalsStep from "./EvalsStep";
import RunsPanel from "./RunsPanel";
import VersionBar from "./VersionBar";
import useEnvViewAs from "./useEnvViewAs";
import BuildRecordPanel from "./BuildRecordPanel";
import RlContractPanel from "./RlContractPanel";
import { parseContractIntent } from "../_mock/chatActions";
import { selectionEditOf } from "../_mock/scenarioEdits";
import { contractEditPlan } from "../_mock/rlContract";
import useRunFitCheck from "../run/useRunFitCheck";
import useRunGroup from "../run/useRunGroup";
import AlsoRunIn from "../run/AlsoRunIn";
import WorldPanel from "./WorldPanel";
import SettingsPanel from "./SettingsPanel";
import { clickable, focusRing } from "../components/clickable";
import {
  compatibilityOf,
  pairingStampOf,
  PAIR_CHECK_LIMIT_MIN,
} from "../_mock/compatibility";
import { buildableAgentsOf } from "../environments/worldSource";
import LogsDrawer from "../components/logs/LogsDrawer";
import useLogClock from "../components/logs/useLogClock";
import { buildLogOf } from "../_mock/sandboxLogs";

/**
 * `setup` marks the items that gate a run — those carry a completion tick and
 * feed the progress counter. The rest are views of the environment itself, so
 * the rail splits them rather than presenting eight equal steps.
 */
/*
  Nikhil's env-first feedback: env is the reusable asset, agent is
  one attribute. Overview names it in one line — the version tested here,
  Switch when production is ahead — and View agent opens it in Agents, where
  everything the agent owns lives.
*/
/*
  Horizontal tabs, unified with the build/review screen (chat on the left,
  tabs on the right). The post-run "Environment" rail entries — Instances,
  Files, Interface, Settings — are dropped; what's left is the contract, the
  world, and grading. The agent isn't a tab: Overview's agent line opens it
  in Agents.
*/
const TABS = [
  { id: "overview", label: "Overview", icon: "solar:widget-5-linear" },
  { id: "world", label: "World & tools", icon: "solar:globe-linear" },
  { id: "contract", label: "Contract", icon: "solar:document-text-linear" },
  { id: "actors", label: "Actors", icon: "solar:users-group-rounded-linear" },
  {
    id: "scenarios",
    label: "Scenarios",
    icon: "solar:layers-minimalistic-linear",
    badge: "scenarios",
  },
  {
    id: "evals",
    label: "Evaluations",
    icon: "solar:global-linear",
    badge: "evals",
  },
  {
    id: "runs",
    label: "Runs",
    icon: "solar:play-circle-linear",
    badge: "runs",
  },
  {
    id: "improvements",
    label: "Epochs",
    icon: "solar:magic-stick-3-linear",
    badge: "improvements",
  },
  {
    id: "rl-training",
    label: "RL training",
    icon: "solar:cpu-bolt-linear",
    badge: "rl-training",
  },
  { id: "history", label: "History", icon: "solar:history-linear" },
  { id: "settings", label: "Settings", icon: "solar:settings-linear" },
];

/*
  The rail groups sibling views so it stays short as features land. World
  holds what defines the environment; Runs holds everything that ran against
  it (simulations, epochs, training runs). A group with more than one view shows
  them as a second row. History stays a tab of its own (environment, agent and
  scenario versions). Settings is a gear at the end of the rail. Every view
  keeps its own step in the URL, so old links still land on the same page.
*/
const TAB_GROUPS = [
  { id: "overview", label: "Overview", children: ["overview"] },
  { id: "setup", label: "World", children: ["world", "contract", "actors"] },
  {
    id: "scenarios",
    label: "Scenarios",
    children: ["scenarios"],
    badge: "scenarios",
  },
  { id: "evals", label: "Evaluations", children: ["evals"], badge: "evals" },
  /* Training runs sit in Runs (Nikhil, 8 Dec): their setup is the RL
     training drawer the header button opens. Not on voice environments. */
  {
    id: "runs",
    label: "Runs",
    children: ["runs", "improvements", "rl-training"],
    badge: "runs",
  },
  /* Every environment, agent and scenario version, so it isn't tucked under
     the environment's own version pill. */
  { id: "history", label: "History", children: ["history"] },
];
/* Inside a group, a view can read differently than its own name, so the
   second row never repeats the group's: World → Tools & data, Runs → Simulations. */
const SUB_TAB_LABEL = {
  world: "Tools & data",
  runs: "Simulations",
  "rl-training": "Training runs",
};

const PANEL_IDS = TABS.map((t) => t.id);
/* Tabs that need a built environment — hidden until the first build finishes. */
const UNBUILT_HIDDEN_TABS = ["runs", "improvements", "rl-training", "history"];

/* Suggested builder prompts per tab — the same console the build screen uses. */
const CHIPS_BY_TAB = {
  overview: [
    "Summarise what's in this environment",
    "What's still missing before we can run?",
    "Explain the tools and rules to me",
  ],
  contract: [
    "When does a run end early?",
    "Add an actor who wants something else",
    "How is a run scored?",
  ],
  scenarios: [
    "Add a dispute case",
    "Add an edge case where a tool fails",
    "Rewrite the rushed-caller persona",
  ],
  evals: [
    "Add a grader for tool-choice correctness",
    "Tighten the hand-off quality bar",
    "Explain what each grader measures",
  ],
  build: ["Why was this tool included?", "What did we infer vs read directly?"],
  runs: ["Summarise the last run", "Which scenarios fail most often?"],
  settings: [
    "Rotate my OpenAI key",
    "Which environment variables is the grader reading?",
    "Change the task timeout to 10 minutes",
  ],
};

/* Setup-gap areas map onto the visible tab that owns the underlying answer,
   so a blocking gap surfaces as a badge on that tab. The agent is Overview →
   Test subject; tools and the sandbox are the World. */
const GAP_AREA_TO_STEP = {
  Agent: "overview",
  Sandbox: "world",
  Tools: "world",
  World: "world",
  Contract: "contract",
  Grading: "evals",
};

/**
 * The environment workspace.
 *
 * Once you are inside an environment, everything else is configuration of that
 * environment — so this is a persistent shell with a progress rail rather than
 * a linear wizard you fall out of. The rail doubles as navigation and as the
 * "what is still missing before I can run" answer.
 */
/* What of a chat turn can be stored: what was said, not its live cards.
   The greeting is written fresh each visit. */
const CHAT_KEPT = 200;
const storableTurn = (t) => {
  if (t.id === "ws-greet") return null;
  const text =
    t.role === "user"
      ? t.text
      : (t.steps || [])
          .filter((x) => x.kind === "note" && typeof x.text === "string")
          .map((x) => x.text)
          .join("\n\n");
  return text ? { id: t.id, role: t.role, text } : null;
};
const restoredTurn = (t) =>
  t.role === "user"
    ? t
    : { id: t.id, role: t.role, steps: [{ kind: "note", text: t.text }] };

export default function EnvironmentWorkspace() {
  const { envId, step = "overview" } = useParams();
  const navigate = useNavigate();
  const { state, dispatch } = useSimStore();
  /* Narrow screens: the header keeps its one line by saying less. */
  const wide = useMediaQuery((t) => t.breakpoints.up("lg"));

  /* Back always lands on the Environments landing page. */
  const goBack = () => navigate(paths.dashboard.simulate.environments);
  /* Asked first when the environment was built but never run. */

  const env =
    getEnvironment(envId) || state.myEnvironments.find((e) => e.id === envId);

  const { envState, patch: storePatch, canRun } = useEnvState(envId);
  /* Roles: a viewer looks at everything but changes nothing — an edit says
     why it didn't happen instead of landing. */
  const gates = useRoleGates();
  const { enqueueSnackbar: notifyRole } = useSnackbar();
  const patch = useCallback(
    (p) =>
      gates.canEdit
        ? storePatch(p)
        : notifyRole(gates.editReason, {
            variant: "info",
            preventDuplicate: true,
          }),
    [gates.canEdit, gates.editReason, storePatch, notifyRole],
  );
  /* Locked = a catalogue template opened as-is. A copy adopted with "Use
     this template" carries `templateId` and is the user's own — editable. */
  const isSeededTemplate = !!envState.seededFromTemplate && !env?.templateId;
  /* A locked release is read-only the same way: copy it to edit. */
  const lockedRelease = envState.lockedRelease || null;
  /* Own = built or adopted by the user (not a catalogue template opened
     as-is): its edits make a new version, so there is no Copy to edit. */
  const ownEnv = !isSeededTemplate;
  const readOnlyEnv = isSeededTemplate || (!!lockedRelease && !ownEnv);
  /* Suggested evaluations picked in the run plan are added on start. */
  const { add: addEvals } = useAppliedEvals(
    envState.evals ? envState : { ...envState, evals: [] },
    patch,
  );
  /* The newest state, for chat confirmations answered after a re-render. */
  const latestEnvState = useRef(envState);
  latestEnvState.current = envState;
  /* Panels see the world of the pinned environment version. */
  const worldEnv = useMemo(
    () => withPinnedWorld(env, envState),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [env, envState.envVersions, envState.activeEnvVersion],
  );
  /* The last build, for its log: the one on record, or — once a finished
     build has been cleared — this world's own first build, rebuilt. */
  const seenBuild = useRef(null);
  if (envState?.versionBuild?.steps?.length)
    seenBuild.current = { envId: env?.id, build: envState.versionBuild };
  const lastBuild = useMemo(() => {
    if (envState?.versionBuild?.steps?.length) return envState.versionBuild;
    /* A build that just finished here keeps its own record (and sandbox). */
    if (seenBuild.current && env?.id && seenBuild.current.envId === env.id)
      return seenBuild.current.build;
    const tools = worldEnv?.tools || [];
    const scenarios = envState?.scenarios || [];
    if (!tools.length && !scenarios.length) return null;
    const at = Date.parse(env?.createdAt || env?.updatedAt || "");
    return firstBuildOf({
      tables: schemaFor(worldEnv, envState) || [],
      tools,
      scenarios: scenarios.map((r) => r.id),
      now: Number.isFinite(at) ? at : Date.now() - 86400000,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [envState?.versionBuild, worldEnv, envState?.scenarios]);
  /* Every new run asks first when the agent calls a tool the world can't answer. */
  /* A run waiting on Review changes: it starts once the edits are saved,
     and is dropped if the review closes without a save. */
  const [runAfterSave, setRunAfterSave] = useState(null);
  const reviewThenRun = (run) => {
    setRunAfterSave(() => run);
    openReviewChanges();
  };
  const { check: checkRunFit, dialog: runFitDialog } = useRunFitCheck(
    env,
    envState,
    patch,
    { locked: readOnlyEnv, onReviewFirst: reviewThenRun },
  );

  // Opening an environment goes straight to it — a boot sequence on every entry
  // is a delay the user did not ask for. The sequence is kept for "Reset state",
  // where re-provisioning is the whole point of pressing the button.
  const [booting, setBooting] = useState(false);

  /* The builder console, unified with the build/review screen. A prototype
     chat: mock replies, seeded greeting once the env resolves. */
  const [turns, setTurns] = useState([]);
  /* "Open in chat" from Review changes: the message the edit came from —
     the last one sent before it. */
  const [focusTurnId, setFocusTurnId] = useState(null);
  const [chatRunning, setChatRunning] = useState(false);
  /* Builder pane can fold down to a rail so the panels get the full width.
     Remembered per browser — a viewer convenience, not shared state. */
  const [builderCollapsed, setBuilderCollapsed] =
    useState(readBuilderCollapsed);
  const [unseenTurns, setUnseenTurns] = useState(0);
  const setCollapsed = (v) => {
    setBuilderCollapsed(v);
    if (!v) setUnseenTurns(0);
    writeBuilderCollapsed(v);
  };
  /* While folded, count builder replies so the rail can say something
     arrived instead of hiding it. */
  const lastTurnCount = useRef(0);
  useEffect(() => {
    const added = turns.length - lastTurnCount.current;
    lastTurnCount.current = turns.length;
    if (
      builderCollapsed &&
      added > 0 &&
      turns[turns.length - 1]?.role === "assistant"
    )
      setUnseenTurns((n) => n + 1);
  }, [turns, builderCollapsed]);
  /* While a design waits, the builder is how it changes — more detail,
     files, answers (builder.md §2) — so it opens on arrival, whatever was
     folded last time. Folding it here still works for this visit. */
  useEffect(() => {
    if (env?.buildStatus === "awaiting_approval") setBuilderCollapsed(false);
  }, [env?.id, env?.buildStatus]); // eslint-disable-line react-hooks/exhaustive-deps
  /* "Edit with builder" pins a chip in the composer — that's a request to
     use the builder, so it opens. */
  useEffect(() => subscribeComposerScaffold(() => setCollapsed(false)), []);
  /* So does a scenario's "From chat" badge, and Add scenarios → From chat. */
  useEffect(() => subscribeOpenBuilderChat(() => setCollapsed(false)), []);
  /*
    Scenario selection published by the table on the Scenarios tab.
    When non-empty, the next chat send is treated as a bulk edit
    against those rows: the reply names them and the selection
    clears on submit so the next message starts fresh.
  */
  /* Subscribe via useSyncExternalStore so React guarantees the header
     button re-renders whenever ScenariosStep publishes a new
     selection — the previous useState + useEffect wire sometimes lost
     the subscription across HMR module swaps. */
  const scenarioSelection = useSyncExternalStore(
    subscribeScenarioSelection,
    getScenarioSelection,
    getScenarioSelection,
  );
  /* What Run will actually run — the selection (or everything) on the pinned
     version, minus what can't stage. The same plan the live run uses, so the
     count here is the count there. */
  const plan = useMemo(
    () =>
      env
        ? runPlan(env, envState, {
            only: scenarioSelection?.ids?.length ? scenarioSelection.ids : null,
          })
        : null,
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      env,
      envState.scenarios,
      envState.envVersions,
      envState.activeEnvVersion,
      scenarioSelection,
    ],
  );
  /* Header trials picker — how many times each scenario runs when the
     user clicks the top-of-page "Run simulation" button (no selection).
     Same PRD AC-10.7 dial as the SelectionBar's picker, but scoped to
     "run all". Run simulation starts straight away with this value. */
  /* Three samples by default — the fewest where a scenario can be flaky
     ("passed twice, failed once") rather than a coin flip read as a verdict. */
  /* …or the environment's own default, set in Settings → Simulation defaults. */
  /* The code drawer, open on a tab: "cli" from Run from code, or
     "package" from the ⋯ menu. */
  const [codeOpen, setCodeOpen] = useState(null);
  /* The run plan a Run button opened: { scenarioIds, trials, also }. */
  const [runPlanReq, setRunPlanReq] = useState(null);
  /* The run plan a builder-chat fix closed, to reopen when it's done. */
  const lastPlanReq = useRef(null);
  /* A run asked for while edits are unsaved: which version it runs on. */
  const [draftAsk, setDraftAsk] = useState(null);
  /* A save asked for after a teammate saved first: { after } to run next. */
  const [clashReq, setClashReq] = useState(null);
  /* ?price=missing shows the held state a missing rate puts a run in. */
  const [searchParams, setSearchParams] = useSearchParams();
  /* Bumped to reopen Overview's Connect agent picker (it reads ?connect=agent
     when it mounts) — "Save and connect my agent" after a scratch build. */
  const [connectKey, setConnectKey] = useState(0);
  const missingRate = searchParams.get("price") === "missing";
  /* The RL training drawer (?rlSetup=1): the header's RL training button,
     the release card's RL row and the empty Training runs list open it. */
  const rlSetupOpen = searchParams.get("rlSetup") === "1";
  const setRlSetup = (on) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (on) next.set("rlSetup", "1");
        else next.delete("rlSetup");
        return next;
      },
      { replace: true },
    );
  /* The old RL endpoint tab (/rl) opens Runs › Training runs; a voice
     environment has none and lands on Simulations. */
  useEffect(() => {
    if (step !== "rl" || !env) return;
    const q = searchParams.toString();
    navigate(
      `${paths.dashboard.simulate.environmentStep(envId, isRlEnv(env) ? "rl-training" : "runs")}${q ? `?${q}` : ""}`,
      { replace: true },
    );
  }, [step, env, envId]); // eslint-disable-line react-hooks/exhaustive-deps
  /* `?build=fk` shows a failed foreign-key check once (builder.md example). */
  const fkDemoUsed = useRef(false);
  /* While a first build runs, the tabs follow it until a tab is picked. */
  const followBuild = useRef(null);
  /* Approve the design: validate the world first (builder.md: a failed
     foreign-key check keeps the design in Needs repair, never a fake
     runnable release), then finish the build. `next` carries a repair. */
  const approveDesign = (next) => {
    const invalid = validateWorld(
      next,
      fkDemoUsed.current ? null : searchParams.get("build"),
    );
    if (invalid) {
      if (invalid.demo) fkDemoUsed.current = true;
      const rows = next.starterScenarios?.length
        ? next.starterScenarios
        : specificScenarioSeeds(next.tools || []);
      dispatch({
        type: "patchEnvironment",
        envId: next.id,
        patch: {
          seed: next.seed,
          repairCheck: {
            ...invalid,
            affected: affectedScenarios(invalid, rows),
            message: `${invalid.orphanRows.toLocaleString()} ${invalid.table} rows point at ${invalid.missing}, which the world doesn't have. The design is kept.`,
          },
        },
      });
      return;
    }
    const fin = finishBuildPatch(
      { ...next, buildStatus: "building" },
      envState,
    );
    if (!fin) return;
    /* The build is shown as it happens (builder.md §4): each part streams
       into its tab, the tabs follow it, and the five release checks run as
       its last step — only then is Save offered. */
    const before = new Set((envState.scenarios || []).map((r) => r.id));
    /* ?build=fail-* stops this build where that case stops (demo). */
    const stopCase = searchParams.get("build");
    const firstBuild = {
      ...firstBuildOf({
        stop: isBuildStopCase(stopCase)
          ? { case: stopCase, no: BUILD_STOP_CASES[stopCase] }
          : null,
        tables: next.seed?.tables || [],
        tools: next.tools || [],
        rules: rulesOf(next, envState).map((r) => r.id),
        scenarios: (fin.statePatch.scenarios || [])
          .filter((r) => !before.has(r.id))
          .map((r) => r.id),
      }),
      /* Built from scratch with nothing left to answer: if all five checks
         pass, the build is exactly the design that was approved, so it is
         saved for you (Approve was the yes). Anything open stops at Review
         and save instead. */
      autoSave:
        !!next.builtFrom?.releaseStep &&
        !designSourcesSummary(next, envState).needsInput,
    };
    dispatch({
      type: "patchEnvState",
      envId: next.id,
      /* Files added to the design join this first version. */
      patch: {
        ...fin.statePatch,
        ...(designSourcesPatch(next, envState) || {}),
        versionBuild: firstBuild,
        releaseChecks: null,
      },
    });
    followBuild.current = true;
    dispatch({
      type: "patchEnvironment",
      envId: next.id,
      patch: {
        ...fin.envPatch,
        seed: next.seed,
        repairCheck: null,
        designPendingAt: null,
      },
    });
    const firstTab = FOLLOW_TAB[firstBuild.steps[0]?.kind];
    if (firstTab)
      navigate(paths.dashboard.simulate.environmentStep(next.id, firstTab), {
        replace: true,
      });
  };
  /* A Run or Re-run elsewhere links here with the plan prefilled. */
  useEffect(() => {
    const req = runPlanRequestOf(searchParams);
    if (!req) return;
    setRunPlanReq(req);
    const next = new URLSearchParams(searchParams);
    RUN_PLAN_PARAMS.forEach((k) => next.delete(k));
    setSearchParams(next, { replace: true });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchParams]);
  /* Trials come from the environment's run defaults (Settings); the run
     plan's "Trials per scenario" changes them for one run. There's no
     header picker — one place per job (Nosang, 1 Dec). */
  const headerTrials = runDefaultsOf(envState).repeats || 3;
  /* Other environments the next run also starts in — one run each, same
     agent version, read together as a group. Empty is a plain run. */
  const [alsoRunIn, setAlsoRunIn] = useState([]);
  const runGroup = useRunGroup(envId);
  /* Header overflow menu (Delete environment) and its confirm step. */
  const [actionsAnchor, setActionsAnchor] = useState(null);
  const [runMenu, setRunMenu] = useState(null);
  /* The run group's picker, opened from the Run menu's third option. */
  const [groupAnchor, setGroupAnchor] = useState(null);
  /* Run a group, from the Run menu. */
  const [groupRunAnchor, setGroupRunAnchor] = useState(null);
  /* The picks as they were when the picker opened — Cancel puts them back. */
  const [groupBefore, setGroupBefore] = useState([]);
  const [confirmDelete, setConfirmDelete] = useState(null);
  /*
    Builder mode — Auto (default) or Guided. In Guided, the builder
    pauses at decisions and asks Claude-style AskUserQuestion cards
    in the chat instead of quietly applying a default. Subscribed
    from the module bus so the composer's picker and the reply
    logic stay in sync.
  */
  const [builderMode, setBuilderModeLocal] = useState("auto");
  useEffect(() => subscribeBuilderMode(setBuilderModeLocal), []);

  /* "Needs input" — the setup-gaps inbox, in a right drawer. Opened from
     the header count, or from the Overview tab's blocking list (via the bus). */
  const [inbox, setInbox] = useState({ open: false, focus: null });
  /* "Check what we found" for a newly connected code agent, opened here. */
  const [foundOpen, setFoundOpen] = useState(false);
  /* The last build's sandbox log, from the ⋯ menu. */
  const [buildLogOpen, setBuildLogOpen] = useState(false);
  const buildLogNow = useLogClock(buildLogOpen, 1000);
  const buildLog =
    buildLogOpen && lastBuild
      ? buildLogOf({
          build: lastBuild,
          agent: envState?.agent,
          now: buildLogNow,
        })
      : null;
  /* Make a copy: null, or { version } when a History entry preselects one. */
  const [copyOpen, setCopyOpen] = useState(null);
  /* Settings is a drawer over the open tab, from the gear. An old
     /settings link opens it over the Overview. */
  const [settingsOpen, setSettingsOpen] = useState(step === "settings");
  useEffect(() => {
    if (step === "settings") setSettingsOpen(true);
  }, [step]);
  const [templateOpen, setTemplateOpen] = useState(false);
  /* A newer release of the world this environment came from. */
  const [reviewOpen, setReviewOpen] = useState(false);
  /*
    ?build=fail-world | fail-scenarios | fail-checks | fail-ours (demo): this
    environment's first build stops in that phase — stored like a real stop,
    so the header, the run button and the Environments list all read it.
    A design still waiting for approval stops when it's approved instead.
  */
  const stopKnob = searchParams.get("build");
  useEffect(() => {
    if (!env || !state.hydrated || !gates.canEdit) return;
    if (!isBuildStopCase(stopKnob)) return;
    if (env.buildStatus === "awaiting_approval") return;
    if (envState.versionBuild?.stop?.case === stopKnob) return;
    storePatch({
      versionBuild: stoppedBuildOf({
        env: worldEnv,
        envState,
        kase: stopKnob,
        /* The world's tables as the World tab lists them. */
        tables: schemaFor(worldEnv, envState),
      }),
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stopKnob, env?.id, env?.buildStatus, state.hydrated]);
  /* ?copy=1 (the environment list's row menu) opens Make a copy. */
  useEffect(() => {
    const p = new URLSearchParams(window.location.search);
    if (p.get("copy") !== "1") return;
    setCopyOpen({});
    p.delete("copy");
    window.history.replaceState(
      window.history.state,
      "",
      `${window.location.pathname}${p.toString() ? `?${p}` : ""}`,
    );
  }, []);
  /* Before a live run: only which tools must never run for real. */
  const [safetyOpen, setSafetyOpen] = useState(false);
  /* The connection check run from the run plan, in place (TH-8877). */
  const [capsChecking, setCapsChecking] = useState(false);
  /* The run plan's in-place rebuild for this environment's own agent. */
  const rebuildForAgent = useRebuildForAgent(worldEnv, envState, patch);
  const { agents: connectedAgents, setAgentValues } = useConnectedAgents();
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
  const { viewAs: viewingOlder } = useEnvViewAs(env, envState);

  /* Release checks run by themselves, once per environment version, as soon
     as it's built — nobody has to know to press Run checks before Lock works.
     They're the environment's own checks, so they cost the person nothing;
     Run checks again stays for a re-run after a fix. */
  const checksVersion = env ? checksStateOf(env, envState).version : null;
  const checksNeeded =
    !!env &&
    state.hydrated &&
    /* Built: seeded environments carry no status, only builds in flight do. */
    !["building", "awaiting_approval"].includes(env.buildStatus) &&
    /* A first build runs them as its own last step. */
    !envState.versionBuild?.first &&
    !readOnlyEnv &&
    !viewingOlder &&
    gates.canEdit &&
    (!envState.releaseChecks ||
      envState.releaseChecks.version !== checksVersion);
  useEffect(() => {
    if (!checksNeeded) return undefined;
    storePatch({ releaseChecksRunning: checksVersion });
    const t = setTimeout(() => {
      storePatch({
        ...runChecksPatch(env, latestEnvState.current),
        releaseChecksRunning: null,
      });
    }, 1600);
    return () => clearTimeout(t);
  }, [checksNeeded, checksVersion, env?.id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(
    () => subscribeGapsInbox((focus) => setInbox({ open: true, focus })),
    [],
  );

  // Adopt on direct navigation so a deep link works from a cold start.
  useEffect(() => {
    if (env && !state.myEnvironments.some((e) => e.id === env.id)) {
      dispatch({
        type: "adoptEnvironment",
        env,
        now: new Date().toISOString(),
      });
    }
  }, [env, state.myEnvironments, dispatch]);

  /* Build from scratch (builder.md §2): an answer to the builder's question
     sets the rule's wording and who takes part, records the answer, and the
     builder says what changed. Approval stays the person's next step. */
  const answerDesignQuestion = (q, answer) => {
    if (answer.pick == null && !answer.other?.trim()) return;
    const res = applyScratchAnswer(env, q, answer);
    dispatch({
      type: "patchEnvironment",
      envId: env.id,
      patch: {
        rules: res.rules,
        actors: res.actors,
        ...(res.surface && { surface: res.surface }),
      },
    });
    const latest = latestEnvState.current;
    patch({
      designQuestions: (latest.designQuestions || []).map((x) =>
        x.id === q.id
          ? {
              ...x,
              answer: answer.other?.trim() || q.options[answer.pick]?.label,
            }
          : x,
      ),
      ...(res.actors.length && {
        actors: [...new Set([...(latest.actors || []), ...res.actors])],
      }),
    });
    setTurns((prev) => [
      ...prev,
      {
        id: `a-${Date.now()}`,
        role: "assistant",
        steps: [
          {
            kind: "note",
            text: `${res.reply} Approve the design on the right when it looks right — nothing is built before that.`,
          },
        ],
      },
    ]);
  };

  /* A design question answered on the design itself (the agent type
     picker) closes its card in the chat too: the card becomes its answer. */
  const answeredDesignKey = (envState?.designQuestions || [])
    .filter((q) => q.answer)
    .map((q) => `${q.id}:${q.answer}`)
    .join("|");
  useEffect(() => {
    const answered = (latestEnvState.current.designQuestions || []).filter(
      (q) => q.answer,
    );
    if (!answered.length) return;
    setTurns((prev) => {
      let changed = false;
      const next = prev.map((t) => {
        if (!t.steps?.some((st) => st.kind === "ask")) return t;
        const steps = t.steps.map((st) => {
          const q =
            st.kind === "ask" &&
            answered.find((x) => x.prompt === st.question?.prompt);
          if (!q) return st;
          changed = true;
          return { kind: "note", text: `${q.prompt} ${q.answer}.` };
        });
        return { ...t, steps };
      });
      return changed ? next : prev;
    });
  }, [answeredDesignKey]); // eslint-disable-line react-hooks/exhaustive-deps

  /* The conversation belongs to one environment: opening another (the same
     screen, a new id) starts its own, instead of greeting with the last one's name. */
  const turnsEnvRef = useRef(null);
  /* The environment whose saved chat is loaded — saving waits for it. */
  const chatLoadedFor = useRef(null);
  useEffect(() => {
    if (!env || !state.hydrated) return;
    const switched =
      turnsEnvRef.current !== null && turnsEnvRef.current !== env.id;
    turnsEnvRef.current = env.id;
    chatLoadedFor.current = env.id;
    /* Built from scratch: the builder's open question waits in the chat,
       one at a time, until it's answered — after a reload too. */
    const openQ =
      env.buildStatus === "awaiting_approval"
        ? (latestEnvState.current.designQuestions || []).find((q) => !q.answer)
        : null;
    /* Files still being read: the builder says so, then what it found once
       the reading is done — never a finding before the page shows it. */
    const readLeft = (env.designReadUntil || 0) - Date.now();
    const readingNote =
      env.buildStatus === "awaiting_approval" && readLeft > 0
        ? `Reading ${designSourcesSummary(env, latestEnvState.current)
            .sources.map((x) => x.name)
            .join(", ")} — I'll say what I found in a moment.`
        : null;
    const greetText = openQ
      ? `I drafted ${env.name} from your description — the design is on the right. One question first: ${openQ.why}`
      : env.buildStatus === "awaiting_approval" &&
          env.builtFrom?.kind === "scratch" &&
          designIsEmpty(env, latestEnvState.current)
        ? emptyDesignGreeting(env, latestEnvState.current)
        : env.buildStatus === "awaiting_approval" &&
            env.builtFrom?.kind === "scratch" &&
            designSourcesSummary(env, latestEnvState.current).sources.length
          ? designFoundGreeting(env, latestEnvState.current)
          : env.buildStatus === "awaiting_approval"
            ? `${env.name}'s design is waiting for your approval — it's on the right. Nothing is built until you approve.`
            : env.buildStatus === "building"
              ? `${env.name} is still building. Once it's ready, ask me to add scenarios, change a rule, or add an evaluation — or edit directly on the right.`
              : `${env.name} is ready. Ask me to add scenarios, change a rule, or add an evaluation — or edit directly on the right.`;
    setTurns((prev) =>
      prev.length && !switched
        ? prev
        : [
            {
              id: "ws-greet",
              role: "assistant",
              steps: [
                {
                  kind: "note",
                  text: readingNote || greetText,
                },
                ...(openQ
                  ? [
                      {
                        kind: "ask",
                        question: {
                          step: 1,
                          total: 1,
                          prompt: openQ.prompt,
                          multiSelect: false,
                          options: openQ.options,
                        },
                        onSubmit: (answer) =>
                          answerDesignQuestion(openQ, answer),
                      },
                    ]
                  : []),
              ],
            },
            ...(latestEnvState.current.chatHistory || []).map(restoredTurn),
          ],
    );
    if (readingNote)
      setTimeout(
        () =>
          setTurns((prev) =>
            prev.map((t) =>
              t.id === "ws-greet"
                ? {
                    ...t,
                    steps: t.steps.map((st, i) =>
                      i === 0 ? { ...st, text: greetText } : st,
                    ),
                  }
                : t,
            ),
          ),
        readLeft + 150,
      );
  }, [env?.id, state.hydrated]); // eslint-disable-line react-hooks/exhaustive-deps
  /* Approving finishes the build here, so the greeting that said the design
     was waiting moves on with it instead of going stale. */
  useEffect(() => {
    if (!env || env.buildStatus !== "ready") return;
    setTurns((prev) =>
      prev.map((t) =>
        t.id === "ws-greet" &&
        /waiting for your approval/.test(t.steps?.[0]?.text || "")
          ? {
              ...t,
              steps: [
                {
                  ...t.steps[0],
                  text: latestEnvState.current?.versionBuild?.first
                    ? `Building ${env.name} from the design you approved. Each part shows on the right as it's written, then the release checks run. A clean build saves itself as v1.`
                    : `${env.name} is ready. Ask me to add scenarios, change a rule, or add an evaluation — or edit directly on the right.`,
                },
                ...t.steps.slice(1),
              ],
            }
          : t,
      ),
    );
  }, [env?.buildStatus]); // eslint-disable-line react-hooks/exhaustive-deps
  /* A first build that stopped: the greeting says where, and what the
     builder can do about it — never "is ready". */
  const stoppedLabel = stoppedStepOf(envState?.versionBuild)?.label || null;
  useEffect(() => {
    if (!env || !stoppedLabel) return;
    setTurns((prev) =>
      prev.map((t) =>
        t.id === "ws-greet"
          ? {
              ...t,
              steps: [
                {
                  ...t.steps[0],
                  text: `The build of ${env.name} stopped at ${stoppedLabel}. What it finished is kept — tell me what to change, or try again from the strip above.`,
                },
                ...t.steps.slice(1),
              ],
            }
          : t,
      ),
    );
  }, [stoppedLabel, turns.length > 0]); // eslint-disable-line react-hooks/exhaustive-deps

  /* The chat is kept with the environment, so a reload still has it and
     Open in chat (Review changes) finds the message an edit came from. */
  useEffect(() => {
    if (!env || chatLoadedFor.current !== env.id) return;
    const kept = turns.map(storableTurn).filter(Boolean).slice(-CHAT_KEPT);
    const had = latestEnvState.current.chatHistory || [];
    const last = (l) => l[l.length - 1];
    if (
      kept.length === had.length &&
      last(kept)?.id === last(had)?.id &&
      last(kept)?.text === last(had)?.text
    )
      return;
    storePatch({ chatHistory: kept });
  }, [turns]); // eslint-disable-line react-hooks/exhaustive-deps

  /* Module-level pub/sub for builder-prompt suggestions. The Edit-scenario
     drawer's suggestion pills emit here; we append the message directly
     to `turns` (rather than routing through `sendChat`) so this doesn't
     depend on `sendChat` being defined below in the file. */
  /* A screen handing the builder a request ("Write scenarios for the new
     tools") — sent as if typed, with the chat unfolded to show it. The
     send itself is defined further down; the ref reaches it. */
  const sendChatRef = useRef(null);
  useEffect(
    () =>
      subscribeBuilderSend((text) => {
        setCollapsed(false);
        sendChatRef.current?.(text);
      }),
    [],
  ); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    return subscribeBuilderPrompt((text) => {
      setTurns((prev) => [
        ...prev,
        { id: `u-${Date.now()}`, role: "user", text },
      ]);
      setChatRunning(true);
      setTimeout(() => {
        setChatRunning(false);
        setTurns((prev) => [
          ...prev,
          {
            id: `a-${Date.now()}`,
            role: "assistant",
            steps: [{ kind: "note", text: workspaceReply(text) }],
          },
        ]);
      }, 900);
    });
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  /* evals.md "Cost consent": additional evaluation is an explicit action —
     an environment's suggested evaluations are never added for you. */

  /* A build runs on the builder page. Left before its last stage, the
     environment would read "Building" forever — so opening it finishes the
     build here: the scenarios it was asked for, its v1, ready. Its first run
     is started by the person, from Run simulation. */
  useEffect(() => {
    if (!state.hydrated || env?.buildStatus !== "building") return;
    const done = finishBuildPatch(env, envState);
    if (!done) return;
    dispatch({ type: "patchEnvState", envId: env.id, patch: done.statePatch });
    dispatch({ type: "patchEnvironment", envId: env.id, patch: done.envPatch });
    /* No run is made here — the first run is started from Run simulation. */
  }, [env?.id, state.hydrated]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(
    () =>
      onFocusChat((at) => {
        const t = new Date(at || 0).getTime();
        const sent = turns
          .map((x) => ({ x, ms: Number(String(x.id).split("-")[1]) || 0 }))
          .filter(({ x, ms }) => x.role === "user" && ms && ms <= t + 1000)
          .sort((a, b) => b.ms - a.ms)[0];
        setCollapsed(false);
        setFocusTurnId(sent?.x.id || null);
        if (!sent)
          enqueueSnackbar(
            "That message is older than this chat keeps, so it can't be shown.",
            { variant: "info" },
          );
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [turns],
  );

  /* A first build (builder.md §4): the page follows what it's writing —
     World, Contract, Scenarios, then Overview for the release checks — until
     the person picks a tab themselves. */
  const firstBuildAt = envState?.versionBuild?.first
    ? envState.versionBuild.at
    : null;
  const stepRef = useRef(step);
  stepRef.current = step;
  useEffect(() => {
    if (!firstBuildAt) return undefined;
    if (followBuild.current === null) followBuild.current = true;
    const tick = () => {
      if (!followBuild.current) return;
      const tab = FOLLOW_TAB[stepKindNow(latestEnvState.current?.versionBuild)];
      if (tab && tab !== stepRef.current)
        navigate(paths.dashboard.simulate.environmentStep(envId, tab), {
          replace: true,
        });
    };
    tick();
    const t = setInterval(tick, 400);
    return () => clearInterval(t);
  }, [firstBuildAt, envId]); // eslint-disable-line react-hooks/exhaustive-deps

  /* The first build done: the builder's note moves on to Review and save. */
  const prevFirstBuild = useRef(firstBuildAt);
  const lastFirstBuild = useRef(null);
  if (envState?.versionBuild?.first)
    lastFirstBuild.current = envState.versionBuild;
  useEffect(() => {
    const was = prevFirstBuild.current;
    prevFirstBuild.current = firstBuildAt;
    if (!was || firstBuildAt || !env) return;
    const build = lastFirstBuild.current;
    const passed = checksStateOf(env, latestEnvState.current).ready;
    /* A clean build of the approved design saves itself, with Undo. */
    const saved = !!build?.autoSave && passed && !env.releaseSavedAt;
    setTurns((prev) =>
      prev.map((t) =>
        t.id === "ws-greet"
          ? {
              ...t,
              steps: [
                {
                  ...t.steps[0],
                  text: saved
                    ? `${env.name} is built, all five checks passed, and it's saved as v1 — it's exactly the design you approved. Connect your agent from Overview to run it, or ask me to change something.`
                    : `${env.name} is built and its release checks ran. Review it and save it as v1 from the card at the top — then connect your agent.`,
                },
                ...t.steps.slice(1),
              ],
            }
          : t,
      ),
    );
  }, [firstBuildAt]); // eslint-disable-line react-hooks/exhaustive-deps

  /* One ending for every build: clean → saved as v1 with Undo (shared with
     the agent build page). The checks run above, on this page. */
  useReleaseAutoSave({ env, envState, dispatch, hydrated: state.hydrated });

  /* Saved: the note moves on to connecting an agent. */
  useEffect(() => {
    if (!env?.releaseSavedAt || !env.builtFrom?.releaseStep) return;
    setTurns((prev) =>
      prev.map((t) =>
        t.id === "ws-greet" && /save it as v1/.test(t.steps?.[0]?.text || "")
          ? {
              ...t,
              steps: [
                {
                  ...t.steps[0],
                  text: `${env.name} v1 is saved, private to this workspace. Connect your agent from Overview to run it — or ask me to add scenarios, change a rule, or add an evaluation.`,
                },
                ...t.steps.slice(1),
              ],
            }
          : t,
      ),
    );
  }, [env?.releaseSavedAt]); // eslint-disable-line react-hooks/exhaustive-deps

  /* "New in vN" labels clear once their tab has been looked at: leaving a
     tab that showed them marks it seen. */
  const lastStep = useRef(step);
  useEffect(() => {
    const prev = lastStep.current;
    lastStep.current = step;
    const news = envState?.versionNews;
    if (prev === step || !news?.unseen?.includes(prev)) return;
    const unseen = news.unseen.filter((t) => t !== prev);
    patch({ versionNews: unseen.length ? { ...news, unseen } : null });
  }, [step]); // eslint-disable-line react-hooks/exhaustive-deps

  /* Validate lands here, on the environment page, whichever tab is open. */
  const validatingEarly = validatingOf(envState);
  const settleRef = useRef(null);
  settleRef.current = () => {
    const done = settleValidating({ env, envState, patch: storePatch });
    if (done && !done.failed && !done.review && done.count)
      enqueueSnackbar(
        `Validated ${done.count} scenario${done.count === 1 ? "" : "s"} on environment ${currentEnvSnapshot(env, envState)?.envLabel || envLabelOf(env, envState, currentEnvVersion(env, envState)?.label)}`,
        { variant: "success" },
      );
  };
  useEffect(() => {
    if (!validatingEarly?.startedAt) return undefined;
    const t = setTimeout(
      () => settleRef.current?.(),
      validateLeftMs(validatingEarly),
    );
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [validatingEarly?.startedAt]);
  /* Training runs' count and the live dot (header button + sub-tab), on a
     clock: runs arrive seconds apart after the first key, so tick quickly
     while more are due and slowly while one is still training. */
  const [rlNow, setRlNow] = useState(() => Date.now());
  const rlDue =
    isRlEnv(env) &&
    rlRunCountOf(envState, rlNow + 60000) > rlRunCountOf(envState, rlNow);
  const rlLive = isRlEnv(env) ? rlRunningCountOf(envState, rlNow) : 0;
  useEffect(() => {
    if (!rlDue && !rlLive) return undefined;
    const t = setInterval(() => setRlNow(Date.now()), rlDue ? 2000 : 30000);
    return () => clearInterval(t);
  }, [rlDue, rlLive]);

  if (!env) {
    /* Still loading the store — a custom-built env lives only in
       myEnvironments, which is empty until hydrate runs. Showing
       "not found" here would flash on every cold load / HMR reload. */
    if (!state.hydrated) {
      return (
        <Box
          sx={{
            p: 2,
            height: "100%",
            minHeight: 420,
            display: "grid",
            placeItems: "center",
          }}
        />
      );
    }
    return (
      <Box sx={{ p: 2 }}>
        <EmptyState
          icon="solar:danger-triangle-linear"
          title="Environment not found"
          body="It may have been removed from your workspace."
          action={
            <Button
              variant="contained"
              color="primary"
              size="small"
              onClick={() => navigate(paths.dashboard.simulate.environments)}
            >
              Back to environments
            </Button>
          }
        />
      </Box>
    );
  }

  const surface = getSurface(env.surface);
  /*
    Env is Live when its build has settled. While derivation is in
    flight (initial build, or a re-derivation triggered by a version
    bump), the builder input is locked because you can't correct a
    world that isn't done being built. Seeded envs default to not
    building, so this is Live by default in the prototype.
  */
  const envLive = env.buildStatus !== "building";
  const awaitingApproval = env.buildStatus === "awaiting_approval";
  /* The design waiting, with no repair to make first: it is the page. */
  const designPage = awaitingApproval && !env.repairCheck;
  /* Built from scratch and checked, not saved yet (builder.md §7 "Ready to
     save"): never shown as Ready until the person saves it. */
  const unsavedFirst =
    !!env.builtFrom?.releaseStep &&
    env.buildStatus === "ready" &&
    !env.releaseSavedAt &&
    !envState.versionBuild;
  /* A new version building after approved changes (a source's proposal). */
  const versionBuilding = !!envState.versionBuild;
  /* A first build that stopped part-way: nothing is building, nothing runs
     until it's tried again and finishes. */
  const buildStopped = isBuildStopped(envState.versionBuild);
  /* Tabs with a part of a new version building, or new and not yet seen. */
  const changedTabs = changedTabsOf(envState);
  const chipLive = envLive && !versionBuilding;

  // Booting the environment is a real thing we do, so we show it happening.
  if (booting) {
    return (
      <Box
        sx={{
          p: 2,
          height: "100%",
          minHeight: 420,
          display: "grid",
          placeItems: "center",
        }}
      >
        <Box
          sx={{
            width: "100%",
            maxWidth: 520,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
          }}
        >
          <ProvisioningPanel
            icon={surface.icon}
            title={`Starting ${env.name}`}
            subtitle="Restoring a clean copy of the environment for this session."
            steps={BOOT_STEPS[surface.stage] || BOOT_STEPS.voice}
            onDone={() => setBooting(false)}
          />
        </Box>
      </Box>
    );
  }

  const go = (s) =>
    navigate(paths.dashboard.simulate.environmentStep(envId, s));

  /*
    Straight into the run.

    The button is already gated on canRun — an agent is connected and there are
    scenarios — which is the same condition the Runs panel's pre-flight checks
    before it will let you start. So landing there first was a summary of a
    question that had just been answered, and a second Start button to press.
    Pre-flight and history stay on the Runs step for when they are the thing
    you came for.
  */
  /* startRun mints a fresh runId and navigates to the live-run view.
     When called with a non-empty scenarioIds array, the ids are
     tacked on as `?only=` (matching the existing subset convention
     LiveRunView already reads) so the run only exercises that
     subset — otherwise the run covers every scenario in the env. */
  const launchRun = (
    scenarioIds,
    trials,
    {
      agent,
      cap,
      alertAt,
      continues,
      snapshot,
      envVersion,
      candidate,
      limits,
      toolReplay,
      compatSubset,
      withAgent,
    } = {},
  ) => {
    const runId = protoRunId(envId, Date.now().toString(36));
    let url = paths.dashboard.simulate.simulationRun(envId, runId);
    const params = new URLSearchParams();
    /* A bridge or backfill from the preview runs an older agent version. */
    if (agent) params.set("agent", agent);
    if (Array.isArray(scenarioIds) && scenarioIds.length > 0) {
      params.set("only", scenarioIds.join(","));
    }
    /*
      PRD §10.2 AC-10.7 — k trials per scenario. Always stated on the
      link, so a run is exactly what was asked for (LiveRunView falls
      back to 3 only for links that carry none).
    */
    const k = Number(trials);
    if (Number.isFinite(k) && k >= 1) {
      params.set("trials", String(Math.min(20, Math.floor(k))));
    }
    /* The run plan's spending limit and warning line. */
    if (cap) params.set("cap", String(cap));
    if (alertAt) params.set("warn", String(Math.round(alertAt * 100)));
    if (continues) params.set("continues", continues);
    if (snapshot) params.set("snapshot", snapshot);
    if (envVersion) params.set("env", envVersion);
    /* A code agent's commit or uploaded archive, picked in the run plan. */
    if (candidate) params.set("candidate", candidate);
    /* The plan's limits — the seed is fixed by the run itself. */
    if (limits?.trialTimeout)
      params.set("timeout", String(limits.trialTimeout));
    if (limits?.runDeadline) params.set("deadline", String(limits.runDeadline));
    if (limits?.stepLimit) params.set("steps", String(limits.stepLimit));
    if (toolReplay) params.set("tools", toolReplay);
    /* Another compatible agent, picked in run setup. */
    if (withAgent) params.set("with", withAgent.key);
    /* A reviewed eligible subset: the requested count and what was blocked travel with it. */
    if (compatSubset) {
      params.set("requested", String(compatSubset.requested));
      params.set("blocked", compatSubset.blocked.join(","));
    }
    const qs = params.toString();
    if (qs) url += `?${qs}`;
    navigate(url);
  };
  /* `also` — other environments to start alongside, as a run group. A
     group runs each environment's own full scenario set, so it never
     carries a selection. */
  /* Every Run opens the run plan first — scope, estimate and limit are
     confirmed before anything starts. */
  /* Saving: straight through, unless a teammate saved this environment
     while these edits were being made — then both changes are shown first. */
  const clash = teammateSaveOf(env, envState);
  const requestSave = (after, note) => {
    if (clash) return setClashReq({ after: after || null, note });
    /* The number Review changes showed on Save is the one the build names. */
    patch(
      saveEnvChangesPatch(env, envState, {
        note,
        shownLabel: pendingCostOf(env, envState)?.label,
      }),
    );
    return after?.();
  };
  /* Runs always use a saved version; with edits unsaved, the person picks —
     the saved one, or save the edits first — never half-finished edits. */
  const runNow = (scenarioIds, trials, { also, saved } = {}) => {
    if (!saved && !readOnlyEnv && pendingEnvChanges(envState).length)
      return setDraftAsk({ scenarioIds, trials, also });
    return checkRunFit(() => setRunPlanReq({ scenarioIds, trials, also }));
  };
  const startPlannedRun = ({
    attempts,
    versions,
    candidate,
    cap,
    alertAt,
    limits,
    compatSubset,
    withAgent,
    suiteIds,
    versionSubsets,
    addEvals: picked,
    envVersion: pickedEnv,
  }) => {
    const req = runPlanReq;
    setRunPlanReq(null);
    if (!req) return;
    if (picked?.length && !readOnlyEnv) addEvals(picked);
    const current = currentAgentVersion(envState)?.label;
    if (versions.length > 1)
      return runGroup.startVersions(versions, {
        trials: attempts,
        cap,
        alertAt,
        /* The picked cases, and per version what its Ready to run holds back. */
        scenarioIds: suiteIds || req.scenarioIds || null,
        subsets: versionSubsets || {},
      });
    if (req.also?.length && !req.scenarioIds?.length && !suiteIds)
      return runGroup.start(req.also, { trials: attempts, cap, alertAt });
    return launchRun(
      compatSubset ? compatSubset.ids : suiteIds || req.scenarioIds,
      attempts,
      {
        agent: versions[0] && versions[0] !== current ? versions[0] : undefined,
        cap,
        alertAt,
        continues: req.continues,
        snapshot: req.snapshot,
        envVersion: pickedEnv || req.envVersion,
        candidate,
        limits,
        toolReplay: req.toolReplay,
        compatSubset,
        withAgent,
      },
    );
  };
  const startRun = (scenarioIds, trials, opts = {}) =>
    runNow(scenarioIds, trials, opts);

  // Unknown steps render Overview, and the rail highlights it, so the URL and
  // the highlighted item never disagree.
  /*
    Evals still need scenarios before anything can be added — an eval's
    variables map onto what a run produces — but that is enforced *on* the
    Evals step, which says so and offers the way forward. Redirecting to
    Scenarios instead made the rail item look broken: you click Evals and
    nothing appears to happen.
  */
  /* Every tab is always there, Runs included — a fresh environment's Runs
     tab says there are no runs yet and offers the baseline run. */
  /* …except while the first build hasn't finished (running or stopped):
     the environment doesn't exist yet, so there's nothing to run, improve,
     chart or version. Those tabs come back once the build finishes. */
  const firstBuildOpen = !!envState?.versionBuild?.first;
  /* RL is for every environment but voice (the backend refuses voice): a
     voice one has no RL training button or Training runs; its release card says why. */
  const rlTab = isRlEnv(env);
  /* RL writes: none while viewing an older version, or on a read-only copy
     before it is locked. */
  const rlPatch =
    viewingOlder || (readOnlyEnv && !envState.lockedRelease) ? null : patch;
  const visibleTabs = (
    firstBuildOpen
      ? TABS.filter((t) => !UNBUILT_HIDDEN_TABS.includes(t.id))
      : TABS
  ).filter((t) => t.id !== "rl-training" || rlTab);

  /* Analytics is gone (Runs already charts pass rate): old links land on
     Runs. RL training is a Runs view; /rl redirects to it (above). */
  const stepId = step === "analytics" ? "runs" : step;
  const panel =
    PANEL_IDS.includes(stepId) &&
    !(stepId === "rl-training" && !rlTab) &&
    !(firstBuildOpen && UNBUILT_HIDDEN_TABS.includes(stepId)) &&
    stepId !== "settings"
      ? stepId
      : "overview";
  /* Which horizontal tab is highlighted — `agent` (no tab of its own) keeps
     Overview lit. */
  const activeTab = visibleTabs.some((t) => t.id === panel)
    ? panel
    : "overview";
  /* The rail shows groups; a group appears while any of its views can. */
  const visibleGroups = TAB_GROUPS.map((g) => ({
    ...g,
    kids: g.children
      .map((id) => visibleTabs.find((t) => t.id === id))
      .filter(Boolean),
  })).filter((g) => g.kids.length);
  /* Settings sits outside the rail (the gear), so no tab is lit for it. */
  const activeGroup =
    visibleGroups.find((g) => g.kids.some((t) => t.id === activeTab)) || null;

  const counts = {
    /* Scenarios in the set — the same count Overview and the version bar show. */
    scenarios:
      scenariosInSet(envState, currentEnvVersion(env, envState)?.label)
        .length || null,
    evals: envState.evals.length || null,
    /* Every row the Runs list shows — manual runs, self-improvement trials and
       the queued one — counted by the same rules the list uses. Counting only
       the manual runs put "2" on the tab above a list of 11. */
    runs: runListCount(env, envState) || null,
    improvements: (envState.optimizations || []).length || null,
    "rl-training": rlTab ? rlRunCountOf(envState, rlNow) || null : null,
  };
  /*
    Setup gaps are shown as amber dots on the rail items that own them
    instead of a dedicated "Needs input" step. Each blocking gap
    surfaces on the panel where the answer belongs — Agent for
    sandbox/tool secrets, Contract for manifest questions, Evaluations
    for grading choices — so a user always knows where to go.
  */
  const allGaps = setupGaps(worldEnv, envState);
  /* The inbox's meter and what a run would cover with optional gaps still
     open (PRD v6 AC-3.7). */
  const gapTally = gapMeter(allGaps);
  const gapCover = gapCoverage(worldEnv, envState, allGaps);
  const gapsByStep = {};
  allGaps.forEach((g) => {
    if (g.status !== "blocking") return;
    const stepId = GAP_AREA_TO_STEP[g.area];
    if (!stepId) return;
    (gapsByStep[stepId] = gapsByStep[stepId] || []).push(g);
  });

  /*
    Reason the Run simulation button is disabled — the same readiness every
    run entry point checks (agent, where it runs, scenarios, evaluations),
    then whether anything selected can actually stage on the pinned version.
  */
  const readiness = runReadiness(envState);
  const runnable = plan?.run.length || 0;
  /* Any blocking gap holds the run — readiness covers the common ones; the
     inbox may hold others (a Live tool with no safe target, consent). */
  const firstBlockingGap = allGaps.find((g) => g.status === "blocking");
  /* A Validate in progress holds only Save — runs use the last saved
     version, so they start anytime. It lands on the environment page, so it
     ends on time whichever tab is open. */
  const validatingNow = validatingOf(envState);
  const runBlockedReason = (() => {
    /* An older version is read-only — runs go on the version in use. */
    if (!gates.canRun) return gates.runReason;
    if (viewingOlder) return "Back to current to run";
    if (buildStopped) return stoppedRunReason(envState.versionBuild);
    if (versionBuilding)
      return `Environment ${envState.versionBuild.shownLabel || envLabelOf(env, envState, envState.versionBuild.label)} is building — runs start when ready`;
    if (!readiness.ready) return readiness.reason;
    if (firstBlockingGap) return `${firstBlockingGap.title} — see Needs input`;
    if (runnable === 0) {
      return plan?.selectionMissing
        ? `None of the selected scenarios are part of environment ${envLabelOf(env, envState, plan.envVersion)}`
        : `Nothing can stage on environment ${envLabelOf(env, envState, plan?.envVersion)} — see the Scenarios tab`;
    }
    return "";
  })();
  const runEnabled =
    canRun &&
    gates.canRun &&
    runnable > 0 &&
    !firstBlockingGap &&
    !viewingOlder &&
    !versionBuilding;

  /*
    The one thing standing between this environment and a run, as a banner
    with the action that resolves it here — the disabled Run button's
    tooltip alone left people not knowing where to click.
  */
  const agentKey = envAgentKey(envState.agent, envId);
  const connectedAgent =
    connectedAgents.find((a) => a.key === agentKey) || envState.agent;
  const agentName = connectedAgent?.name || "the agent";
  /* Simulated ↔ Live, for an agent that can run either way — switched from
     Settings → Runs (the header shows a chip only when runs aren't simulated). */
  const runModeSwitch =
    envState?.agent && !envState?.twinBacking?.services?.length
      ? runModeSwitchOf(connectedAgent)
      : null;
  const switchRunMode = runModeSwitch
    ? () => {
        if (runModeSwitch.to === "live" && needsToolSafety(connectedAgent))
          return setSafetyOpen(true);
        setAgentValues(agentKey, { runMode: runModeSwitch.to });
        enqueueSnackbar(
          runModeSwitch.to === "live"
            ? `${agentName} runs live — its real tools are called, except the ones marked never for real.`
            : `${agentName} runs simulated — its tool calls are answered by this environment's world.`,
          { variant: "success" },
        );
        return null;
      }
    : null;
  /* Run the agent's connection check from the run plan without leaving it:
     the same check as Agent → Capabilities, saved on the agent, so the
     plan's capability rows update where they are. */
  /* key: the agent being checked — the run plan can pick another
     compatible agent, and the check belongs to that pair. */
  /* opts.onDone({ passed, failed }) hears the outcome (the builder chat
     reports it there); opts.quiet skips the toast the chat replaces. */
  const runCapsCheck = (
    agentNow = connectedAgent,
    key = agentKey,
    opts = {},
  ) => {
    if (capsChecking || !agentNow || !pairCheckable(agentNow)) return;
    /* A platform agent (Vapi, Retell…): the pair's check reaches it through
       the platform and places no call (Karthik's run readiness), saved for
       this environment. */
    if (!checksConnection(agentNow)) {
      setCapsChecking(true);
      setTimeout(() => {
        setAgentValues(key, {
          platformChecks: {
            ...(agentNow.values?.platformChecks || {}),
            [env.id]: { at: new Date().toISOString() },
          },
          checkUnavailable: null,
          checkedOn: {
            ...(agentNow.values?.checkedOn || {}),
            [env.id]: pairingStampOf(worldEnv, envState),
          },
        });
        setCapsChecking(false);
        opts.onDone?.({ passed: true, failed: [] });
        if (!opts.quiet)
          enqueueSnackbar("Checked — Ready to run is updated for this agent.", {
            variant: "success",
          });
      }, 1800);
      return;
    }
    const found = foundValuesOf(agentNow);
    const spec = connectionSpecOf(agentNow, found);
    setCapsChecking(true);
    setTimeout(
      () => {
        /* A check that fails on our side (?check=unavailable shows it):
           nothing about the pairing is learned, so it counts against
           nothing and runs aren't held. One that runs past its limit
           (?check=timeout) fails the pairing: runs are refused. */
        const knob = new URLSearchParams(window.location.search).get("check");
        if (knob === "unavailable" || knob === "timeout") {
          const timedOut = knob === "timeout";
          setAgentValues(key, {
            checkUnavailable: {
              at: new Date().toISOString(),
              timedOut,
              reason: timedOut
                ? `It didn't finish within ${PAIR_CHECK_LIMIT_MIN} minutes`
                : "The test world couldn't be prepared on our side",
            },
          });
          setCapsChecking(false);
          opts.onDone?.({ passed: false, failed: [], unavailable: true });
          enqueueSnackbar(
            timedOut
              ? `The check didn't finish within ${PAIR_CHECK_LIMIT_MIN} minutes — runs of this pairing are refused until a check passes.`
              : "The check couldn't run on our side — runs aren't held. Try again later.",
            { variant: timedOut ? "error" : "info" },
          );
          return;
        }
        const out = runConnectionCheck(agentNow, spec, found.tools);
        const failed = out.results.filter((r) => r.state === "failed").length;
        /* Saved with the pairing it covered, so a newer environment version
           or edited scenarios make it stale. */
        setAgentValues(key, {
          ...checkSavedPatch(agentNow.values, out),
          checkUnavailable: null,
          checkedOn: {
            ...(agentNow.values?.checkedOn || {}),
            [env.id]: pairingStampOf(worldEnv, envState),
          },
        });
        setCapsChecking(false);
        opts.onDone?.({
          passed: out.passed,
          failed: out.results.filter((r) => r.state === "failed"),
        });
        if (!opts.quiet)
          enqueueSnackbar(
            out.passed
              ? "Connection ready — every check passed."
              : `${failed} check${failed === 1 ? "" : "s"} failed — the fix is in Ready to run.`,
            { variant: out.passed ? "success" : "warning" },
          );
      },
      450 * (checksFor(spec).length + 1),
    );
  };
  /* Fixes made in place in the run plan (Ready to run), for the agent picked
     there: one connection field or the tools' routing (saved on that agent,
     then its check runs again), the environment's release checks, or a
     rebuild for this environment's own agent. */
  const runReleaseChecks = () => {
    const v = checksStateOf(env, envState).version;
    storePatch({ releaseChecksRunning: v });
    setTimeout(() => {
      storePatch({
        ...runChecksPatch(env, latestEnvState.current),
        releaseChecksRunning: null,
      });
      enqueueSnackbar("Release checks finished — Ready to run is updated.", {
        variant: "info",
      });
    }, 1600);
  };
  const fixKitOf = (key) => {
    const own = !key || key === agentKey;
    const a = own ? connectedAgent : connectedAgents.find((x) => x.key === key);
    if (!a) return null;
    const k = own ? agentKey : key;
    const spec = connectionSpecOf(a, foundValuesOf(a));
    return {
      agent: a,
      spec,
      applyRepair: (fixId, value) => {
        const p = inlineRepairPatch(a.values, spec, fixId, value);
        setAgentValues(k, p);
        runCapsCheck({ ...a, values: { ...(a.values || {}), ...p } }, k);
      },
      /* Several fixes at once (grouped blockers, 13 Nov): saved together,
         then one check — not one check per fix. */
      applyRepairs: (items, opts = {}) => {
        let vals = { ...(a.values || {}) };
        let merged = {};
        items.forEach(({ fixId, value }) => {
          const p = inlineRepairPatch(vals, spec, fixId, value);
          /* Each patch carries the whole spec; keep only what it changes, so
             a later fix doesn't undo an earlier one. */
          const changed = Object.fromEntries(
            Object.entries(p.connection || {}).filter(
              ([key, v]) => spec?.[key] !== v,
            ),
          );
          const connection = {
            ...spec,
            ...(merged.connection || {}),
            ...changed,
          };
          merged = { ...merged, ...p, connection };
          vals = { ...vals, ...merged };
        });
        setAgentValues(k, merged);
        runCapsCheck({ ...a, values: vals }, k, opts);
      },
      runReleaseChecks: gates.canEdit ? runReleaseChecks : null,
      releaseRunning:
        envState.releaseChecksRunning === checksStateOf(env, envState).version,
      rebuild:
        own && gates.canEdit
          ? () =>
              rebuildForAgent(
                runPlanReq?.agent || currentAgentVersion(envState)?.label,
              )
          : null,
    };
  };

  /*
    Fix with builder chat (14 Nov): the run plan closes and the builder
    chat — the same one that built the environment — takes the fixes, says
    what it reads and changes, asks when there is a real choice, applies
    them and re-checks the pair. It never starts the run: it ends with one
    button back to the run plan.
  */
  /*
    A stopped first build. Try again resumes from the step that stopped —
    what it finished is kept — and the page follows it again. The change
    that can fix it: the builder chat, with the failure pinned in the
    composer and the request written (send it, or edit it first); or, when
    the agent couldn't be reached, the agent's connection.
  */
  const retryStoppedBuild = () => {
    const build = latestEnvState.current.versionBuild;
    if (!isBuildStopped(build)) return;
    if (isBuildStopCase(searchParams.get("build"))) {
      const next = new URLSearchParams(searchParams);
      next.delete("build");
      setSearchParams(next, { replace: true });
    }
    patch({ versionBuild: resumedBuildOf(build) });
    followBuild.current = true;
  };
  const fixStoppedBuild = (fix) => {
    if (fix?.kind === "connection") {
      navigate(
        envState.agent
          ? `${paths.dashboard.agents}/connected/${agentIdOf(agentKey)}?tab=connections`
          : `${paths.dashboard.simulate.environmentStep(envId, "overview")}?connect=agent`,
        envState.agent
          ? {
              state: {
                from: "environment",
                envId,
                envName: env?.name,
                back: `${paths.dashboard.simulate.environmentStep(envId, "overview")}`,
                backLabel: `Back to ${env?.name || "the environment"}`,
              },
            }
          : undefined,
      );
      return;
    }
    if (fix?.kind !== "builder") return;
    setCollapsed(false);
    setTimeout(
      () =>
        injectComposerScaffold({
          label: fix.chip,
          prompt: fix.context,
          icon: "solar:stop-circle-linear",
          draft: fix.draft,
        }),
      260,
    );
  };
  /* The builder's answer to a pinned build stop: it makes the change, says
     so, and the strip's one way on is Try again. */
  const answerBuildStop = (trimmed) => {
    const build = latestEnvState.current.versionBuild;
    const view = buildStopOf(build, {
      scenarios: latestEnvState.current.scenarios || [],
      agent: latestEnvState.current.agent,
    });
    if (!view?.fix?.context || !trimmed.startsWith(view.fix.context))
      return false;
    const stamp = Date.now();
    const [say, ...oks] = view.fix.reply;
    setTurns((prev) => [
      ...prev,
      { id: `u-stop-${stamp}`, role: "user", text: trimmed },
      {
        id: `a-stop-${stamp}`,
        role: "assistant",
        title: "Fixing the build",
        steps: [
          { kind: "note", text: say },
          ...oks.map((o) => ({ label: o.ok, result: o.sub || "" })),
          {
            kind: "note",
            text: `Done. Try again from ${view.phase.short} to finish the build — what it finished is kept.`,
          },
        ],
      },
    ]);
    patch({
      versionBuild: { ...build, stop: { ...build.stop, fixedAt: stamp } },
    });
    return true;
  };

  const fixInBuilderChat = (jobs, key) => {
    if (!jobs?.length) return;
    const kit = fixKitOf(key);
    lastPlanReq.current = runPlanReq;
    setRunPlanReq(null);
    setCollapsed(false);
    const stamp = Date.now();
    const tid = `a-fix-${stamp}`;
    const ask =
      jobs.length === 1
        ? builderPromptFor(jobs[0].kind, jobs[0].row)
        : `Fix these ${jobs.length} before the run:\n${jobs.map((j) => `• ${builderPromptFor(j.kind, j.row)}`).join("\n")}`;
    setTurns((prev) => [
      ...prev,
      { id: `u-fix-${stamp}`, role: "user", text: ask },
      { id: tid, role: "assistant", title: "Fixing for the run", steps: [] },
    ]);
    const push = (step) =>
      setTurns((prev) =>
        prev.map((t) =>
          t.id === tid ? { ...t, steps: [...t.steps, step] } : t,
        ),
      );
    const wait = (ms) => new Promise((r) => setTimeout(r, ms));
    (async () => {
      const asks = jobs.flatMap((j) =>
        builderStepsFor(j.kind, j.row).filter((s) => s.t === "ask"),
      ).length;
      let asked = 0;
      for (const j of jobs) {
        for (const s of builderStepsFor(j.kind, j.row)) {
          // eslint-disable-next-line no-await-in-loop
          await wait(650);
          if (s.t === "say") push({ kind: "note", text: s.text });
          else if (s.t === "ok") push({ label: s.text, result: s.sub || "" });
          else if (s.t === "ask") {
            asked += 1;
            // eslint-disable-next-line no-await-in-loop
            await new Promise((res) =>
              push({
                kind: "ask",
                question: {
                  step: asked,
                  total: asks,
                  prompt: s.text,
                  multiSelect: false,
                  options: s.options.map((label) => ({ label })),
                },
                onSubmit: (ans) => res(ans),
                onSkip: () => res({ pick: 0 }),
              }),
            );
          }
        }
      }
      await wait(400);
      push({
        kind: "note",
        text: "Re-checking the pair with the fixes in place.",
      });
      const repairs = jobs
        .filter((j) => j.kind === "tools")
        .map((j) => ({ fixId: j.row.fixId }));
      if (jobs.some((j) => j.kind === "release")) kit?.runReleaseChecks?.();
      if (jobs.some((j) => j.kind === "rebuild")) kit?.rebuild?.();
      const out = await new Promise((res) => {
        if (repairs.length && kit?.applyRepairs)
          kit.applyRepairs(repairs, { quiet: true, onDone: res });
        else setTimeout(() => res({ passed: true, failed: [] }), 1600);
      });
      /* Named as the run plan's rows name them, not the check's steps. */
      const AREA = {
        starts: "Starts and replies",
        replies: "Starts and replies",
        continuity: "Starts and replies",
        tools: "Tools wired to the test world",
        cancel: "Run can be stopped",
      };
      const left = [
        ...new Set((out.failed || []).map((r) => AREA[r.id] || r.label)),
      ];
      if (out.unavailable)
        push({
          kind: "note",
          text: "The check couldn't run on our side, so nothing about the pair changed. Runs aren't held.",
        });
      push({
        kind: "node",
        node: (
          <BuilderFixResult
            passed={!!out.passed}
            left={left}
            onOpen={() =>
              setRunPlanReq(lastPlanReq.current || { scenarioIds: null })
            }
          />
        ),
      });
    })();
  };
  /* The pair's check runs for an agent we start or call, and for a platform
     agent (through its platform, no call placed). */
  function pairCheckable(a) {
    return checksConnection(a) || sourceKindOf(a) === "platform";
  }
  /* Run setup: this environment's agent first, then any other connected
     agent of the same type — each with whether it's ready to run here. */
  const runAgentChoices = (() => {
    const typeId = envState.agent?.typeId;
    const others = buildableAgentsOf(connectedAgents).filter(
      (a) => a.key !== agentKey && typeId && a.typeId === typeId,
    );
    return [
      {
        key: agentKey,
        name: agentName,
        version: currentAgentVersion(envState)?.label,
        current: true,
      },
      ...others.map((a) => ({
        key: a.key,
        name: a.name,
        version: a.production || a.latest || "v1",
        /* Its versions, for the run plan's version pick (#57). */
        versions: [
          ...new Set(
            [
              a.production || a.latest || "v1",
              ...(a.versions || []).map((v) => v.label).reverse(),
            ].filter(Boolean),
          ),
        ],
        current: false,
      })),
    ];
  })();
  const nextStep = (() => {
    if (viewingOlder) return null;
    /* Awaiting approval, the review above is the one next step. */
    if (env.buildStatus === "awaiting_approval" || versionBuilding) return null;
    /* Built from scratch: Review and save above is the next step — an agent
       is connected after the release is saved (builder.md §5). */
    if (env.builtFrom?.releaseStep && !env.releaseSavedAt) return null;
    /* Sealed runs go ahead on what we read. Checking it is optional and
       about the agent, so it lives in the agent's Finish setting up list,
       not as a banner here (the plan has it on the connect side only). */
    if (runEnabled) return null;
    if (!readiness.ready) {
      /* Live needs one answer; the rest of the review is optional. Sealed
         needs none, so it's offered as the way out. */
      if (readiness.foundCheck) {
        const toSealed = runModeSwitchOf(connectedAgent)?.to === "sealed";
        return {
          title: "Mark the tools that must never run for real to run live.",
          line: "Everything else we read is optional to check.",
          actionLabel: "Mark the tools",
          onAction: () => setSafetyOpen(true),
          ...(toSealed && {
            secondaryLabel: "Run simulated instead",
            onSecondary: () => {
              setAgentValues(agentKey, { runMode: "sealed" });
              enqueueSnackbar(
                `${agentName} runs simulated — its tool calls are answered by this environment's world.`,
                { variant: "success" },
              );
            },
          }),
        };
      }
      /* Consent is given right here (the same form as the agent's
         Connections tab, saved to the agent) — nobody leaves to agree. */
      const consentGap =
        readiness.gap === "gap_live_consent" &&
        !isSeededTemplate &&
        allGaps.find((g) => g.code === "gap_live_consent");
      if (consentGap)
        return {
          title: "Let us call your agent for tests first to run.",
          line: "A run makes real calls to it, with its real tools.",
          actionLabel: "Give consent",
          onAction: () => setInbox({ open: true, focus: consentGap.id }),
        };
      return {
        title: `${readiness.reason.replace(/ on Overview$/, "")} to run.`,
        actionLabel: readiness.href ? "Open agent" : "Open Overview",
        onAction: () =>
          readiness.href ? navigate(readiness.href) : go("overview"),
      };
    }
    if (firstBlockingGap)
      return {
        title: `Answer ${gapTally.blocking === 1 ? "1 question" : `${gapTally.blocking} questions`} to run.`,
        line: firstBlockingGap.title,
        actionLabel: "Open Needs input",
        onAction: () => setInbox({ open: true, focus: firstBlockingGap.id }),
      };
    if (runnable === 0)
      return {
        title: "No scenario can run yet.",
        line: runBlockedReason.replace(/ — see the Scenarios tab$/, ""),
        actionLabel: "Open Scenarios",
        onAction: () => go("scenarios"),
      };
    return null;
  })();

  /*
    What the next Run meters, and the pre-check at that paid boundary
    (AC-16.7, AC-16.8). Counted over exactly what Run will take — the
    selection, or the plan minus what sits out on an open optional gap —
    times the repeats picked. A refusal holds Run with the standard limit
    message; a budget warning lets it go and says so quietly.
  */
  const headerSelCount = scenarioSelection?.ids?.length || 0;
  const headerGrouped =
    headerSelCount === 0 &&
    alsoRunIn.some((id) =>
      runGroup.candidates.some((c) => c.envId === id && c.ready),
    );
  /* One count of what Run takes, everywhere it's said (button, Repeats,
     tooltip, the Evaluations cost): runScopeOf — the plan minus what sits
     out on an open optional question. A selection or a group is its own run. */
  const scope = runScopeOf(worldEnv, envState, { plan, gaps: allGaps });
  const meteredScenarios =
    runEnabled && gapTally.blocking === 0 && !headerSelCount && !headerGrouped
      ? scope.count
      : runnable;
  /* A run group's other environments, priced in the plan with this one —
     each runs its own runnable scenarios. */
  const alsoScopes = (
    runPlanReq?.scenarioIds?.length ? [] : runPlanReq?.also || []
  )
    .map((id) => {
      const e = envOf(state, id);
      const es = state.byEnv?.[id];
      if (!e || !es) return null;
      return {
        env: e,
        envState: es,
        scenarios: runScopeOf(e, es).count,
        evals: (es.evals || []).map(resolveEval).filter(Boolean),
      };
    })
    .filter(Boolean);
  /* Run from code previews the same estimate the run plan opens with. */
  const codeEstimate = codeOpen
    ? estimateRunPlan({
        env,
        envState,
        scenarios: meteredScenarios,
        attempts: Number(headerTrials) || 3,
        versions: [currentAgentVersion(envState)?.label].filter(Boolean),
        evals: (envState.evals || []).map(resolveEval).filter(Boolean),
        runLocation: envState?.agent?.values?.runLocation || null,
      })
    : null;
  const sitOut = Math.max(0, runnable - meteredScenarios);
  /* How many open questions those wait on — counted, never named by gap id. */
  const sitOutGaps = scope.sitOutGaps;

  /* Leave first, then drop it: while this page is mounted, the adopt-on-open
     effect would put a missing environment straight back. */
  const deleteEnvironment = (target) => {
    setConfirmDelete(null);
    navigate(paths.dashboard.simulate.environments, { replace: true });
    dispatch({ type: "removeEnvironment", envId: target.id });
  };

  /* Fork — a fresh environment carrying everything this one is (world, tools
     and their answers, rules, scenarios, evaluations, actors, gap answers, and
     the agent it tests) but none of its runs or history, then lands on it.
     Versions restart at v1 so the fork's lineage is its own; a clone-backed
     fork gets its own sandbox rather than sharing this one's. */
  /* Make a copy (catalogue.md): `opts` from the dialog — a name, the
     source version, duplicate or fork, the scenarios it keeps, and for a
     fork the agent it tests. Called bare (a save clash's "save a copy"),
     it's the whole environment as a fork, as before. */
  const forkEnvironment = (opts = {}) => {
    const suffix = Math.random().toString(36).slice(2, 8);
    const forkedId = `${env.id}-fork-${suffix}`;
    const now = new Date().toISOString();
    const keep = opts.scope?.ids ? new Set(opts.scope.ids) : null;
    const forked = {
      ...env,
      /* A copy doesn't inherit the source's save-as-template wish. */
      saveAsTemplate: undefined,
      templateAuto: undefined,
      id: forkedId,
      name: opts.name || `${env.name} · fork`,
      custom: true,
      adoptedAt: undefined,
      buildProgress: undefined,
      forkedFrom: env.id,
      /* What it was copied from, and how — the source stays as it was. */
      copyOf: {
        envId: env.id,
        envName: env.name,
        version: opts.version || envState.activeEnvVersion || null,
        kind: opts.kind || "fork",
        scope: opts.scope
          ? {
              id: opts.scope.id,
              label: opts.scope.label,
              count: opts.scope.ids.length,
            }
          : null,
      },
    };
    dispatch({ type: "adoptEnvironment", env: forked, now });
    /* History stays behind; everything else comes along. */
    const carried = carriedEnvState(envState);
    const lockedFrom = envState.lockedRelease;
    const twin = envState.twinBacking;
    const agentLabel = currentAgentVersion(envState)?.label;
    dispatch({
      type: "patchEnvState",
      envId: forkedId,
      patch: {
        ...carried,
        /* A copy of a locked release is editable and not comparable with its scores. */
        ...(lockedFrom && {
          copiedFromLocked: { envId: env.id, version: lockedFrom.version },
        }),
        twinBacking: freshTwin(twin, forkedId, now),
        agentVersions: envState.agentVersions
          ? envState.agentVersions.map((v) => ({ ...v }))
          : undefined,
        /* The fork starts from the world as it stands — including tools a
           rebuild taught it — not from the first build's. */
        envVersions: [
          {
            id: `${forkedId}-v1`,
            label: "v1",
            createdAt: now,
            note: `${opts.kind === "duplicate" ? "Duplicated" : "Forked"} from ${env.name} at ${opts.version ? snapshotNameOf(env, envState, opts.version) : currentVersionName(env, envState) || `environment ${currentEnvVersion(env, envState).label}`}${keep ? ` — ${keep.size} of ${(envState.scenarios || []).length} scenarios` : ""}.`,
            scenarios: (envState.scenarios || []).length,
            changed: [],
            tools: worldToolsFor(env, envState),
            ...(agentLabel && { builtFor: agentLabel }),
          },
        ],
        activeEnvVersion: "v1",
        activeAgentVersion: agentLabel || null,
        /* A fork tests what its source tested — pinned only if that was. */
        agentVersionPinned: !!envState.agentVersionPinned,
        /* Scenarios a rebuild added are part of this world now; a scoped
           copy keeps only the ones picked. */
        scenarios: (envState.scenarios || [])
          .filter((sc) => !keep || keep.has(sc.id))
          .map((sc) =>
            sc.addedInEnv
              ? { ...sc, addedInEnv: "v1", provedAgainst: "v1" }
              : sc,
          ),
        seededFromTemplate: false,
        /* A fork to another agent starts with none, so taking the new one
           doesn't re-register the source's agent under the fork's name. */
        ...(opts.agent && { agent: null, agentVersions: [] }),
      },
    });
    /* A fork tests another agent: it takes that agent from the start. */
    if (opts.agent)
      dispatch({
        type: "changeEnvAgent",
        envId: forkedId,
        agent: agentRecordOf(opts.agent),
        versions: opts.agent.versions,
        activeLabel: opts.agent.production || opts.agent.latest,
      });
    setCopyOpen(null);
    navigate(paths.dashboard.simulate.environmentDetail(forkedId));
  };

  /* A locked template (isSeededTemplate, above) is read-only until forked:
     the env-version dropdown, versions, agent and world edits are locked, and
     Fork sits beside Run simulation. */

  /* A copy customized without an agent leads with the changes asked for. */
  /* While the design waits there's no environment to ask about yet — the
     builder takes detail and files instead, so no canned questions. */
  const chips = awaitingApproval
    ? []
    : [
        ...(envState?.customizeRequest && !envState?.customizeApplied
          ? [`Apply the changes: ${envState.customizeRequest}`]
          : []),
        ...(CHIPS_BY_TAB[activeTab] || CHIPS_BY_TAB.overview),
      ];
  /* A source opened from a citation: World & tools, with it open. */
  const openSource = (id) =>
    navigate(
      `${paths.dashboard.simulate.environmentStep(envId, "world")}${id ? `?source=${encodeURIComponent(id)}` : ""}`,
    );
  /*
    Files attached in builder chat (roadmap data.md): each uploads on its
    own; once they've settled, the readable ones join the environment's
    sources (not its world yet) and the builder proposes what to do with
    them — rules, seed tables, cases — each citing its passage or row.
  */
  /* Scenarios from attached files: one per step and branch each describes. */
  const proposeFromFiles = (files, ask) => {
    const latest = latestEnvState.current;
    const existing = new Set((latest.scenarios || []).map((sc) => sc.id));
    const fresh = files
      .flatMap((f) =>
        scenariosFromScript(env, f.name).map((r) => ({
          ...r,
          chatAsk: ask,
          fromFile: f.name,
        })),
      )
      .filter((r) => !existing.has(r.id));
    const names = files.map((f) => f.name).join(", ");
    const say = (steps) =>
      setTurns((prev) => [
        ...prev,
        { id: `a-sop-${Date.now()}`, role: "assistant", steps },
      ]);
    if (!fresh.length) {
      say([
        {
          kind: "note",
          text: `Every step in ${names} already has a scenario. Tell me what's missing and I'll write it.`,
        },
      ]);
      return;
    }
    const batch = stampNewBatch(fresh, {
      env,
      envState: latest,
      source: "chat",
      actor: currentUser(),
    });
    const stamped = batch.rows.map((r) => asProposal(r, "chat"));
    patch({ scenarios: [...(latest.scenarios || []), ...stamped] });
    const n = stamped.length;
    const warn = [unanswerableNote(batch), rejectedNote(batch)]
      .filter(Boolean)
      .join(" ");
    say([
      {
        kind: "note",
        text: `Wrote ${n} scenario${n === 1 ? "" : "s"} from ${names} — one per step and branch it describes: ${stamped.map((sc) => String(sc.title || "").toLowerCase()).join("; ")}. ${n} proposed — add ${n === 1 ? "it" : "them"} below or on the Scenarios tab.${warn ? ` ${warn}` : ""}`,
      },
      {
        kind: "node",
        node: (
          <ChatAddProposals envId={env.id} ids={stamped.map((sc) => sc.id)} />
        ),
      },
    ]);
  };

  const sendFiles = (text, files) => {
    const names = files.map((f) => f.name).join(", ");
    setTurns((prev) => [
      ...prev,
      {
        id: `u-${Date.now()}`,
        role: "user",
        text: text ? `${text} · Attached: ${names}` : `Attached: ${names}`,
      },
      {
        id: `a-files-${Date.now()}`,
        role: "assistant",
        steps: [
          {
            kind: "note",
            text: `Reading ${files.length === 1 ? "the file" : `${files.length} files`} — each uploads on its own, so one failing keeps the others and your message.`,
          },
          {
            kind: "node",
            node: (
              <AttachmentsCard
                files={files}
                onDone={(read) => {
                  const usable = read.filter((s) => s.status !== "unsupported");
                  patch({
                    sources: [
                      ...(latestEnvState.current.sources || []),
                      ...read,
                    ],
                  });
                  /* A call script, SOP or runbook attached with an ask for
                     scenarios ("add scenarios from this") becomes the
                     scenarios its steps describe — proposed, with Add. */
                  if (usable.length && text && detectAddScenariosIntent(text)) {
                    proposeFromFiles(usable, text);
                    return;
                  }
                  setTurns((prev) => [
                    ...prev,
                    {
                      id: `a-proposal-${Date.now()}`,
                      role: "assistant",
                      steps: usable.length
                        ? [
                            {
                              kind: "note",
                              text: `Here's what I'd change${text ? ` for “${text}”` : ""}. Expected answers stay with the grader; everything else cites where it came from.`,
                            },
                            {
                              kind: "node",
                              node: (
                                <DataProposalCard
                                  env={env}
                                  sourceIds={usable.map((s) => s.id)}
                                  onOpenSource={openSource}
                                />
                              ),
                            },
                          ]
                        : [
                            {
                              kind: "note",
                              text: "None of those can be read here, so nothing changes. Attach a PDF, text, Markdown, CSV or JSON file.",
                            },
                          ],
                    },
                  ]);
                }}
              />
            ),
          },
        ],
      },
    ]);
  };

  /* Files added while the design waits (builder.md §1, data.md §1–3):
     they add up; the same name with new contents replaces its earlier copy;
     an identical copy is skipped. Each new or changed file then updates
     the design below — the records, tools and cases its words call for —
     and the builder says exactly what changed. */
  const addFilesToDesign = async (files, typed = "") => {
    const read = await readDesignFiles(files);
    const latest = latestEnvState.current;
    const merged = mergeDesignFiles(latest, read);
    patch({ sources: merged.sources });
    /* New files are read before the design shows them (builder.md §1). */
    if (merged.fresh.length)
      dispatch({
        type: "patchEnvironment",
        envId: env.id,
        patch: { designReadUntil: Date.now() + 3600 },
      });
    const res = designFromSourcesPatch(env, merged.fresh, merged.sources);
    if (res)
      dispatch({
        type: "patchEnvironment",
        envId: env.id,
        patch: res.envPatch,
      });
    const fileRules = merged.fresh.reduce(
      (n, f) => n + (f.parsed?.passages || []).filter((x) => x.rule).length,
      0,
    );
    const list = (xs) => xs.join(", ");
    const csvTables = merged.fresh
      .filter((f) => f.parsed?.kind === "table")
      .map(
        (f) =>
          `the ${f.parsed.table} records (${(f.parsed.accepted ?? f.parsed.rows ?? 0).toLocaleString()} rows, from ${f.name})`,
      );
    const parts = [
      ...csvTables,
      res?.added.tables.length &&
        `${res.added.tables.length} table${res.added.tables.length === 1 ? "" : "s"} (${list(res.added.tables.map((t) => t.name))})`,
      res?.added.tools.length &&
        `${res.added.tools.length} tool${res.added.tools.length === 1 ? "" : "s"} (${list(res.added.tools.map((t) => t.name))})`,
      fileRules && `${fileRules} cited rule${fileRules === 1 ? "" : "s"}`,
      res?.added.cases.length &&
        `${res.added.cases.length} scenario${res.added.cases.length === 1 ? "" : "s"}`,
    ].filter(Boolean);
    const lines = [
      merged.added.length && `Added ${list(merged.added)}.`,
      merged.replaced.length &&
        `Replaced the earlier ${list(merged.replaced)} with this copy.`,
      merged.skipped.length &&
        `${list(merged.skipped)} ${merged.skipped.length === 1 ? "is" : "are"} already in the design — skipped.`,
      merged.fresh.length &&
        (parts.length
          ? `Added to the design: ${parts.join(", ")}.`
          : "Nothing new for the design from it — it reads as background for the agent."),
      res?.replacedGenerated?.length &&
        `${list(res.replacedGenerated)} now ${res.replacedGenerated.length === 1 ? "comes" : "come"} from your file instead of generated rows.`,
      "Nothing is built until you approve.",
    ].filter(Boolean);
    setTurns((prev) => [
      ...prev,
      {
        id: `u-${Date.now()}`,
        role: "user",
        text: typed || read.map((f) => f.name).join(", "),
      },
      {
        id: `a-${Date.now()}`,
        role: "assistant",
        steps: [{ kind: "note", text: lines.join(" ") }],
      },
    ]);
    setCollapsed(false);
  };

  const sendChat = (text, files = []) => {
    const trimmed = (text || "").trim();
    /* While the design waits, files join the design (the first version),
       not a proposal for a next one. */
    if (files?.length && awaitingApproval) {
      addFilesToDesign(files, trimmed);
      return undefined;
    }
    if (files?.length) return sendFiles(trimmed, files);
    if (!trimmed) return;
    if (answerBuildStop(trimmed)) return undefined;
    /* While the design waits (builder.md §2), more detail goes into the
       design: the records, tools and rules it names join the proposal on the
       right. Nothing is guessed, and nothing is built before approval. */
    if (
      awaitingApproval &&
      !(latestEnvState.current.designQuestions || []).some((q) => !q.answer)
    ) {
      const res = designDetailPatch(
        env,
        trimmed,
        latestEnvState.current.sources || [],
      );
      const asked = new Set(
        (latestEnvState.current.designQuestions || []).map((q) => q.id),
      );
      const fresh = res ? res.questions.filter((q) => !asked.has(q.id)) : [];
      if (res) {
        dispatch({
          type: "patchEnvironment",
          envId: env.id,
          patch: res.envPatch,
        });
        if (fresh.length)
          patch({
            designQuestions: [
              ...(latestEnvState.current.designQuestions || []),
              ...fresh.map((q) => ({ ...q, answer: null })),
            ],
          });
      }
      const { tables = [], tools = [], rules = [] } = res?.added || {};
      const parts = [
        tables.length &&
          `${tables.length === 1 ? "a table" : `${tables.length} tables`} (${tables.map((t) => t.name).join(", ")})`,
        tools.length &&
          `${tools.length === 1 ? "a tool" : `${tools.length} tools`} (${tools.map((t) => t.name).join(", ")})`,
        rules.length &&
          `${rules.length === 1 ? "a rule" : `${rules.length} rules`}`,
      ].filter(Boolean);
      setTurns((prev) => [
        ...prev,
        { id: `u-${Date.now()}`, role: "user", text: trimmed },
        {
          id: `a-${Date.now()}`,
          role: "assistant",
          steps: [
            {
              kind: "note",
              text: res
                ? `Added ${parts.join(", ")} to the design on the right.${fresh.length ? " One question about it first:" : " Approve it when it looks right — nothing is built before that."}`
                : "I couldn't find what the agent does in that, so the design is unchanged. Say what it works with and what it does — for example “it triages new issues: labels, assigns and closes duplicates” or “customers and their orders; it can look up an order and refund up to $200”.",
            },
            ...fresh.slice(0, 1).map((q) => ({
              kind: "ask",
              question: {
                step: 1,
                total: 1,
                prompt: q.prompt,
                multiSelect: false,
                options: q.options,
              },
              onSubmit: (answer) => answerDesignQuestion(q, answer),
            })),
          ],
        },
      ]);
      return undefined;
    }
    /*
      Snapshot the selection at the moment of send. If the user has
      rows checked on the Scenarios tab, treat the message as a bulk
      edit against those rows — the reply names them and the
      selection clears so the next message starts fresh.
    */
    const sel = scenarioSelection;
    const hasSelection = (sel?.ids?.length || 0) > 0;
    setTurns((prev) => [
      ...prev,
      { id: `u-${Date.now()}`, role: "user", text: trimmed },
    ]);
    setChatRunning(true);
    if (hasSelection) clearScenarioSelection();

    /*
      Handed over by Review imported evidence: change one drafted scenario
      ("Edit with the builder"), or cover what some imported cases need
      ("Update environment"). The drafts stay waiting for review either way.
    */
    const importAsk = importChatOf(trimmed, latestEnvState.current, {
      by: currentUser().name,
    });
    if (importAsk) {
      setTimeout(() => {
        setChatRunning(false);
        if (importAsk.patch) patch(importAsk.patch);
        setTurns((cur) => [
          ...cur,
          {
            id: `a-${Date.now()}-${cur.length}`,
            role: "assistant",
            steps: [{ kind: "note", text: importAsk.reply }],
          },
        ]);
      }, 900);
      return undefined;
    }

    /*
      A correction to the contract after the build — a rule, a use case, or
      the values a tool argument allows. Says what it costs first (the
      environment version it makes, the scenarios it sends to Re-check),
      then asks; confirmed, it lands the same way the Contract tab's Edit
      does. Asked for Live on a tool that writes, it says no.
    */
    const contractIntent = !hasSelection
      ? parseContractIntent(trimmed, { env, envState })
      : null;
    if (contractIntent) {
      const say = (text) =>
        setTurns((cur) => [
          ...cur,
          {
            id: `a-${Date.now()}-${cur.length}`,
            role: "assistant",
            steps: [{ kind: "note", text }],
          },
        ]);
      setTimeout(() => {
        setChatRunning(false);
        if (contractIntent.kind === "liveRefused") {
          say(
            `${contractIntent.tool} writes data, so it can't run Live — Live is only for read-only tools, once you allow it for that tool. It stays simulated against the world, recorded or fixed; change it on the World tab.`,
          );
          return;
        }
        if (isSeededTemplate) {
          say(
            "This is a catalogue template, so its contract is read-only. Fork it from the header, then ask again.",
          );
          return;
        }
        const plan = contractEditPlan(
          env,
          latestEnvState.current,
          contractIntent.edit,
        );
        if (!plan.ok) {
          say(plan.error);
          return;
        }
        setTurns((prev) => [
          ...prev,
          {
            id: `a-${Date.now()}`,
            role: "assistant",
            steps: [
              { kind: "note", text: plan.costLine },
              {
                kind: "ask",
                question: {
                  step: 1,
                  total: 1,
                  prompt: `${plan.title}?`,
                  multiSelect: false,
                  options: [
                    {
                      label: plan.draft
                        ? "Add to unsaved changes"
                        : `Save environment ${plan.next}`,
                      description: plan.detail,
                    },
                    {
                      label: "Leave the contract as it is",
                      description: "Nothing changes and no version is made.",
                    },
                  ],
                },
                onSubmit: (answer) => {
                  if (answer.pick !== 0 || answer.other?.trim()) {
                    say("Left the contract as it is.");
                    return;
                  }
                  /* Re-planned against the newest state — something may have moved. */
                  const latest = latestEnvState.current;
                  const again = contractEditPlan(
                    env,
                    latest,
                    contractIntent.edit,
                  );
                  if (!again.ok) {
                    say(again.error);
                    return;
                  }
                  /* From the chat: Review changes names it as the source. */
                  patch({ ...again.patch(latest), changeSource: "chat" });
                  const n = again.affected.length;
                  if (again.draft) {
                    say(
                      `Added to your unsaved changes — ${again.detail}. Save in Review changes to make environment ${again.next}.`,
                    );
                    return;
                  }
                  say(
                    `Saved as environment ${again.next} — ${again.detail}. ${n ? `${n} scenario${n === 1 ? " is" : "s are"} marked Re-check on the Scenarios tab.` : "No scenario needed a re-check."} The Contract tab shows the change.`,
                  );
                },
                onSkip: () => say("Left the contract as it is."),
              },
            ],
          },
        ]);
      }, 700);
      return;
    }

    const sayWith =
      (...extra) =>
      (text) =>
        setTurns((cur) => [
          ...cur,
          {
            id: `a-${Date.now()}-${cur.length}`,
            role: "assistant",
            steps: [{ kind: "note", text }, ...extra],
          },
        ]);
    const say = (text) =>
      setTurns((cur) => [
        ...cur,
        {
          id: `a-${Date.now()}-${cur.length}`,
          role: "assistant",
          steps: [{ kind: "note", text }],
        },
      ]);

    /* "Add 10 more scenarios" / "add scenarios for callers disputing a double
       charge" really appends them — as proposals, reviewed on the Scenarios
       tab like every other source. */
    const addIntent = !hasSelection ? detectAddScenariosIntent(trimmed) : null;
    const proposeScenarios = (described, intent) => {
      const latest = latestEnvState.current;
      const existing = new Set((latest.scenarios || []).map((sc) => sc.id));
      const fresh = described
        ? scenariosFromDescription(
            env,
            described,
            intent.asked ? intent.count : 3,
          )
        : scenarioPoolFor(env, latest)
            .filter((sc) => !existing.has(sc.id))
            .slice(0, intent.count);
      if (fresh.length === 0) {
        say(
          "Every scenario I can derive is already in. Tell me what's missing and I'll write it.",
        );
        return;
      }
      /* Stamped like every other add route — tools, proof, the environment
         version it was added under — so the tool check runs here too. */
      const batch = stampNewBatch(
        fresh.map((r) => ({ ...r, chatAsk: described || trimmed })),
        { env, envState: latest, source: "chat", actor: currentUser() },
      );
      /* Chat-written scenarios get the same review every other source does:
         they land proposed, and join the environment only once someone
         adds them on the Scenarios tab. */
      const stamped = batch.rows.map((r) => asProposal(r, "chat"));
      const warn = [unanswerableNote(batch), rejectedNote(batch)]
        .filter(Boolean)
        .join(" ");
      patch({ scenarios: [...(latest.scenarios || []), ...stamped] });
      const added = stamped.length;
      /* A described ask only asked for a number if it named one. */
      const requested = described && !intent.asked ? added : intent.count;
      const shortfall = added < requested;
      const review = `${added} proposed — add ${added === 1 ? "it" : "them"} below or on the Scenarios tab.`;
      /* The add happens where it was asked — same add as the Scenarios tab. */
      const addStep = {
        kind: "node",
        node: (
          <ChatAddProposals envId={env.id} ids={stamped.map((sc) => sc.id)} />
        ),
      };
      sayWith(addStep)(
        (described
          ? `Wrote ${added} scenario${added === 1 ? "" : "s"} for “${described}” — ${stamped.map((sc) => sc.summary.toLowerCase()).join("; ")}. ${review}${shortfall ? ` That's every angle I can see; describe another for more.` : ""}`
          : shortfall
            ? `${review} (The derivation pool only had ${added} unused rows left.)`
            : review) + (warn ? ` ${warn}` : ""),
      );
    };

    /*
      Guided mode: the builder pauses at a real decision before acting. The
      one it can act on from here is writing scenarios — which kind — and the
      answer is what it writes. Anything else gets the same plain reply as
      Auto: nothing is "applied" that wasn't.
    */
    if (builderMode === "guided" && addIntent && !describedAsk(trimmed)) {
      setTimeout(() => {
        setChatRunning(false);
        const q = guidedScenarioQuestion();
        setTurns((prev) => [
          ...prev,
          {
            id: `a-${Date.now()}`,
            role: "assistant",
            steps: [
              { kind: "note", text: "Before I write them, one decision:" },
              {
                kind: "ask",
                question: q,
                onSubmit: (answer) => {
                  const picked = q.options[answer.pick];
                  const described =
                    answer.other?.trim() || picked?.description || null;
                  proposeScenarios(described, addIntent);
                },
                onSkip: () => proposeScenarios(null, addIntent),
              },
            ],
          },
        ]);
      }, 900);
      return;
    }

    setTimeout(() => {
      setChatRunning(false);
      if (addIntent) {
        proposeScenarios(describedAsk(trimmed), addIntent);
        return;
      }
      /* With scenarios selected, only what the Scenarios tab can do to a
         selection is done — archive, restore, must-pass — as the next set
         version. Everything else is said plainly. */
      if (hasSelection) {
        if (isSeededTemplate) {
          say(
            "This is a catalogue template, so its scenarios are read-only. Fork it from the header, then ask again.",
          );
          return;
        }
        const out = selectionEditOf(trimmed, sel.rows, latestEnvState.current, {
          by: currentUser().name,
        });
        if (out.patch) patch(out.patch);
        say(out.reply);
        return;
      }
      say(workspaceReply(trimmed));
    }, 900);
  };
  sendChatRef.current = sendChat;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        height: "100%",
        minHeight: 0,
      }}
    >
      {/* ── environment header: one row, nothing that wraps ── */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 3,
          py: 1.25,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Tooltip title="Back" arrow>
          <IconButton
            size="small"
            aria-label="Back"
            onClick={goBack}
            sx={{ color: "text.tertiary" }}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={18} />
          </IconButton>
        </Tooltip>

        <Box minWidth={0} flex={1}>
          {/* One line at any width: the name truncates but never disappears,
              chips keep their shape, and the quieter ones step out first. */}
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ minWidth: 0, flexWrap: "nowrap" }}
          >
            <Tooltip
              arrow
              title={[env.name, env.tagline].filter(Boolean).join(" — ")}
              enterDelay={400}
            >
              <Typography
                noWrap
                sx={{
                  /* The page-title size every page uses (16/24, 600). */
                  fontSize: 15,
                  lineHeight: "24px",
                  fontWeight: 600,
                  minWidth: 72,
                  flexShrink: 1,
                }}
              >
                {env.name}
              </Typography>
            </Tooltip>
            {/*
              Env status pill. `Ready` = fully booted and accepting
              edits from the builder console + inline. When the env is
              still being derived (or re-derived on a version bump),
              flips to a purple `Building` pill (the environments table's
              colour) and the builder input
              locks — you can't correct a world that isn't done being
              built.
            */}
            <Tooltip
              arrow
              title={
                awaitingApproval
                  ? "The design is waiting for your approval. Nothing is built until you approve it."
                  : unsavedFirst
                    ? "Built and checked, but not saved. Save it as v1 to keep it and connect an agent."
                    : buildStopped
                      ? "The build stopped part-way. What it finished is kept — try again to finish it."
                      : versionBuilding
                        ? "A new version is building from the changes you approved. Runs start once it's ready."
                        : chipLive
                          ? "Environment is ready. You can edit via the builder or inline."
                          : "Environment is still being built. Editing resumes when it's ready."
              }
            >
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{
                  px: 0.75,
                  height: 22,
                  borderRadius: "4px",
                  cursor: "default",
                  flexShrink: 0,
                  whiteSpace: "nowrap",
                  /* Ready is the quiet default — it steps out on narrow screens. */
                  display:
                    chipLive && !awaitingApproval && !unsavedFirst
                      ? { xs: "none", lg: "flex" }
                      : "flex",
                  color:
                    awaitingApproval || unsavedFirst
                      ? "status.warning.fg"
                      : buildStopped
                        ? "text.secondary"
                        : chipLive
                          ? "status.success.fg"
                          : "primary.main",
                  bgcolor:
                    awaitingApproval || unsavedFirst
                      ? "status.warning.bg"
                      : buildStopped
                        ? "action.hover"
                        : chipLive
                          ? "status.success.bg"
                          : "status.discovery.bg",
                  border: "1px solid",
                  borderColor:
                    awaitingApproval || unsavedFirst
                      ? "status.warning.border"
                      : buildStopped
                        ? "divider"
                        : chipLive
                          ? "status.success.border"
                          : "status.discovery.border",
                }}
              >
                <Box
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor:
                      awaitingApproval || unsavedFirst
                        ? "status.warning.solid"
                        : buildStopped
                          ? "text.disabled"
                          : chipLive
                            ? "status.success.solid"
                            : "primary.main",
                    animation:
                      chipLive || buildStopped
                        ? undefined
                        : "env-pulse 1.4s ease-in-out infinite",
                    "@keyframes env-pulse": {
                      "0%,100%": { opacity: 0.4 },
                      "50%": { opacity: 1 },
                    },
                  }}
                />
                {/* "Ready", not "Live" — Live now names how a run reaches the agent (the chip beside it). */}
                <Typography sx={{ typography: "s3", fontWeight: 600 }}>
                  {awaitingApproval
                    ? "Awaiting approval"
                    : unsavedFirst
                      ? "Built · not saved"
                      : buildStopped
                        ? "Build stopped"
                        : versionBuilding
                          ? `Building ${envState.versionBuild.shownLabel || envLabelOf(env, envState, envState.versionBuild.label)}`
                          : chipLive
                            ? "Ready"
                            : "Building"}
                </Typography>
              </Stack>
            </Tooltip>
            {/* "env vN ▾": switch or roll back the environment version. */}
            {!awaitingApproval && !unsavedFirst && (
              <EnvVersionMenu
                env={env}
                envState={envState}
                patch={patch}
                readOnly={readOnlyEnv}
                onHistory={() => go("history")}
              />
            )}
            {/* The pair check, said where people look (handover: the
                ~15-minute re-check after a new default showed little). */}
            {capsChecking && (
              <Stack
                direction="row"
                alignItems="center"
                spacing={0.5}
                sx={{
                  px: 0.75,
                  height: 22,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  flexShrink: 0,
                  whiteSpace: "nowrap",
                }}
              >
                <Box
                  component="span"
                  sx={{
                    width: 6,
                    height: 6,
                    borderRadius: "50%",
                    bgcolor: "primary.main",
                    animation: "env-pulse 1.4s ease-in-out infinite",
                  }}
                />
                <Typography
                  sx={{
                    typography: "s3",
                    fontWeight: 600,
                    color: "text.secondary",
                  }}
                >
                  Checking the agent with this environment…
                </Typography>
              </Stack>
            )}
            {/*
              Sealed · Live · Prompt only (RSI PRD "Environments, defined"):
              where the agent runs and how its tools are answered — which is
              how much a pass here proves. Quiet outline, the drift chip's
              shape. A browser environment names how many sites its
              browser may open (T36).
            */}
            {(() => {
              const chips = [];
              if (envState?.agent) {
                /* A SaaS sandbox answers the agent's app calls in sandboxed copies
                   reset between runs — nothing reaches the real apps — so it
                   reads Sealed whatever kind of agent it tests. */
                const sandboxed = !!envState?.twinBacking?.services?.length;
                const pk = sandboxed
                  ? { kind: "sealed", label: "Simulated" }
                  : proofKindOf(envState.agent);
                /* Sealed is the normal case (and the Overview's agent line says so);
                   only Live or Prompt only earns a header chip — they change what a run
                   does or proves, right where Run is pressed. */
                /* An agent that can run either way shows its mode here and
                   switches on click — Live asks for the never-for-real tools first. */
                const modeSwitch = sandboxed
                  ? null
                  : runModeSwitchOf(connectedAgent);
                const switchMode = modeSwitch ? switchRunMode : null;
                /* Simulated is the normal case — no chip; Live or Prompt only
                   changes what a run proves, so it shows where Run is pressed. */
                if (pk.kind !== "sealed")
                  chips.push({
                    ...(switchMode && { onClick: switchMode }),
                    key: "proof",
                    /* "Runs:" says what the chip describes, so it doesn't read as a second status beside Ready. */
                    prefix: "Runs:",
                    icon:
                      pk.kind === "sealed"
                        ? "solar:lock-keyhole-minimalistic-linear"
                        : pk.kind === "live"
                          ? "solar:plug-circle-linear"
                          : "solar:document-text-linear",
                    label: pk.label,
                    tip:
                      pk.kind === "prompt-only"
                        ? "Prompt only — checked by running the prompt without your tools."
                        : pk.kind === "live"
                          ? "Live — the agent runs in your account and its tools reach real systems. Only the starting state is checked."
                          : sandboxed
                            ? "Simulated — the agent's calls to these apps land in sandboxed copies, reset between runs."
                            : modeSwitch
                              ? "Simulated — your agent runs where serve() runs; its tool calls are routed to this environment's world."
                              : env?.runsOn === "local" ||
                                  env?.builtFrom?.worldSource?.runsOn ===
                                    "local"
                                ? "Simulated — tool calls are answered by this environment's world, running on your machine through the CLI."
                                : "Simulated — tool calls are answered by this environment's world in our sandbox.",
                    ...(modeSwitch && {
                      tipAction: `Click to ${modeSwitch.to === "live" ? "run live — real tools are called" : "run sealed — the world answers tools"}.`,
                    }),
                  });
              }
              /* "Managed in code" lives in the Code drawer — the header's Code button opens it. */
              if (isBrowserAgent(env)) {
                const n = allowedSitesOf(env, envState).length;
                chips.push({
                  key: "sites",
                  icon: "solar:global-linear",
                  label: `${n} allowed site${n === 1 ? "" : "s"}`,
                  tip: "The browser opens only these sites. Anything else is blocked and reported in the trial.",
                  tipAction: "Click to see them.",
                  onClick: () =>
                    navigate(
                      paths.dashboard.simulate.environmentStep(envId, "world"),
                    ),
                });
              }
              return chips.map((c) => (
                <Tooltip
                  key={c.key}
                  arrow
                  title={c.tipAction ? `${c.tip} ${c.tipAction}` : c.tip}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.5}
                    onClick={c.onClick}
                    sx={{
                      px: 0.75,
                      height: 22,
                      borderRadius: "4px",
                      cursor: c.onClick ? "pointer" : "default",
                      border: "1px solid",
                      borderColor: "divider",
                      color: "text.secondary",
                      flexShrink: 0,
                      whiteSpace: "nowrap",
                      display: { xs: "none", md: "flex" },
                    }}
                  >
                    <Iconify icon={c.icon} width={12} />
                    <Typography sx={{ typography: "s3", fontWeight: 600 }}>
                      {c.prefix && (
                        <Box
                          component="span"
                          sx={{
                            fontWeight: 500,
                            color: "text.tertiary",
                            mr: 0.5,
                          }}
                        >
                          {c.prefix}
                        </Box>
                      )}
                      {c.label}
                    </Typography>
                  </Stack>
                </Tooltip>
              ));
            })()}
            {/*
              Drifted (PRD v7 §4.10.5): a new agent version raised nudges
              nobody has answered. E and S stay pinned meanwhile; the chip
              opens the inbox. A dismissed nudge leaves a quieter badge.
            */}
            {(() => {
              /* One card per agent version — the chip names the version, not
                 a count — or the scenario step a rebuild left. */
              const card = versionCardOf(envState);
              const step = scenarioStepOf(envState);
              const open = card?.status === "open" || step?.status === "open";
              if (!card && !step) return null;
              const label =
                card?.status === "open"
                  ? `Agent ${card.newest} changed`
                  : step?.status === "open"
                    ? "Update scenarios"
                    : "Changes skipped";
              return (
                <Tooltip
                  arrow
                  title={
                    card?.status === "open"
                      ? `Agent ${card.newest} changed. The environment and scenarios stay as they are until you rebuild them.`
                      : step?.status === "open"
                        ? "The environment was rebuilt; its scenarios are the next step."
                        : "The agent's changes were skipped — the environment and scenarios stayed as they are. Review them again any time."
                  }
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.5}
                    {...clickable(() => openGapsInbox("nudges"))}
                    sx={{
                      ...focusRing,
                      px: 0.75,
                      height: 22,
                      borderRadius: "4px",
                      cursor: "pointer",
                      border: "1px solid",
                      flexShrink: 0,
                      whiteSpace: "nowrap",
                      borderColor: open ? "text.secondary" : "divider",
                      color: open ? "text.primary" : "text.secondary",
                      "&:hover": { bgcolor: "action.hover" },
                    }}
                  >
                    <Iconify
                      icon="solar:branching-paths-up-linear"
                      width={12}
                    />
                    <Typography sx={{ typography: "s3", fontWeight: 600 }}>
                      {label}
                    </Typography>
                  </Stack>
                </Tooltip>
              );
            })()}
            {/* No env-version chip here — the version bar under the header
                shows agent × env and opens the same history. */}
            {/*
              Twin-backing badge. Present on every tab so the reader
              always knows "this env's world is a live sandbox, not a
              seed table." Count reflects how many services are twinned.
              Tooltip surfaces the service names without needing to
              navigate to Overview or Settings.
            */}
            {envState?.twinBacking?.services?.length > 0 && (
              <Tooltip
                classes={{ tooltip: "ds-hovercard" }}
                arrow
                title={
                  <Box>
                    <Typography
                      sx={{
                        typography: "s3",
                        fontWeight: 600,
                        color: "text.primary",
                        mb: 0.5,
                      }}
                    >
                      Sandboxed apps
                    </Typography>
                    <Typography
                      sx={{ typography: "s3", color: "text.primary" }}
                    >
                      Sandboxed copies of{" "}
                      {envState.twinBacking.services.join(", ")} — reset between
                      runs.
                    </Typography>
                  </Box>
                }
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.5}
                  sx={{
                    px: 0.75,
                    height: 22,
                    borderRadius: "4px",
                    color: "primary.main",
                    bgcolor: "status.discovery.bg",
                    border: (t) =>
                      `1px solid ${t.palette.status.discovery.border}`,
                    cursor: "default",
                  }}
                >
                  <Iconify
                    icon="solar:server-square-linear"
                    width={12}
                    sx={{ color: "primary.main" }}
                  />
                  <Typography
                    sx={{
                      typography: "s3",
                      fontWeight: 600,
                      letterSpacing: 0.3,
                    }}
                  >
                    {`${envState.twinBacking.services.length} sandboxed app${envState.twinBacking.services.length === 1 ? "" : "s"}`}
                  </Typography>
                </Stack>
              </Tooltip>
            )}
          </Stack>
        </Box>

        {/*
          Reset state only makes sense for a clone/twin-backed env, where it
          re-provisions the live sandbox (zero activity counters, bump
          provisionedAt to drop prior runs). A clone never expires. A plain seeded
          env has no live sandbox to reset between runs — each simulated run is
          self-contained — so the button is hidden there.
        */}
        {envState?.twinBacking && (
          <Button
            variant="outlined"
            size="small"
            startIcon={<Iconify icon="solar:restart-linear" width={16} />}
            onClick={() => {
              const now = new Date().toISOString();
              const services = envState.twinBacking.services || [];
              patch({
                twinBacking: {
                  ...envState.twinBacking,
                  provisionedAt: now,
                  activity: Object.fromEntries(
                    services.map((s) => [s, { requests: 0, failures: 0 }]),
                  ),
                },
              });
              setBooting(true);
            }}
            sx={{ color: "text.primary", borderColor: "divider" }}
          >
            Reset state
          </Button>
        )}
        {/* Header-anchored primary actions. Stay in the top-right in
            BOTH the empty-selection state (runs every scenario) and
            the active-selection state (runs the selected subset) so
            the button never jumps as the user checks boxes. The label
            switches scope automatically; repeats come from the pill. */}
        {(() => {
          const selectedCount = scenarioSelection?.ids?.length || 0;
          /* Only environments that can still run join the group. */
          const groupWith =
            selectedCount > 0
              ? []
              : alsoRunIn.filter((id) =>
                  runGroup.candidates.some((c) => c.envId === id && c.ready),
                );
          /* Optional gaps still open: the run goes ahead without what rests on
             them, and says how much of the suite that leaves (AC-3.7). */
          const partial = runEnabled && gapTally.blocking === 0 && sitOut > 0;
          /* The Run button's menu: the other environments this agent is
             tested in ("Also run in"). Off while rows are selected — a
             selection is its own run. */
          const groupable = runGroup.candidates.length > 0;
          const showRunMenu = !selectedCount && groupable;
          const runLabel =
            selectedCount > 0
              ? "Run selected"
              : groupWith.length
                ? `Run in ${groupWith.length + 1}`
                : wide
                  ? "Run simulation"
                  : "Run";
          const gapTip = !runEnabled
            ? runBlockedReason
            : partial && !selectedCount && !groupWith.length
              ? `${sitOut} of the ${runnable} scenarios that can run sit out — they wait on ${sitOutGaps === 1 ? "1 open question" : `${sitOutGaps} open questions`} in Needs input. Answer or accept the defaults to run them all.`
              : "";
          /* No cost tooltip on Run (user, 2 Dec): opening Run shows the
             plan and its estimate. Only why it can't run, or who sits out. */
          const runTip = gapTip;
          /* Before approval nothing exists to run or to fill in — the
             design is the whole page, so the header has no run controls. */
          if (awaitingApproval) return null;
          /* An agent change is one card here (and its scenario step one
             more) — counted as such, never as the changes inside it. */
          const agentCard = versionCardOf(envState);
          const agentStep = scenarioStepOf(envState);
          const openSuggestions =
            (agentCard?.status === "open" ? 1 : 0) +
            (agentStep?.status === "open" ? 1 : 0);
          const openGaps =
            gapTally.blocking + gapTally.optional + openSuggestions;
          /* With rows checked on Scenarios, the selection bar carries Repeats
             and Run simulation (N) — the header steps aside so there's one. */
          const runInSelectionBar =
            activeTab === "scenarios" && selectedCount > 0;
          return (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ flexShrink: 0 }}
            >
              {/* Needs input — the count of what's open; red only when
                  something blocks the run. */}
              <Tooltip
                arrow
                title={
                  openGaps
                    ? [
                        "Needs input",
                        gapTally.line,
                        agentCard?.status === "open"
                          ? `Agent ${agentCard.newest} changed`
                          : agentStep?.status === "open"
                            ? "Scenarios to update"
                            : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")
                    : `Needs input · ${gapTally.resolved} resolved, nothing open`
                }
              >
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => setInbox({ open: true, focus: null })}
                  aria-label="Needs input"
                  startIcon={<Iconify icon="solar:inbox-linear" width={16} />}
                  sx={{
                    whiteSpace: "nowrap",
                    color: "text.primary",
                    borderColor: "divider",
                    minWidth: 0,
                    "& .MuiButton-startIcon": {
                      mr: openGaps ? 0.75 : 0,
                      ml: 0,
                    },
                  }}
                >
                  {openGaps > 0 && (
                    <>
                      {/* Icon and count only; the words are on hover. */}
                      <Box
                        component="span"
                        sx={{
                          ml: 0,
                          px: 0.625,
                          minWidth: 18,
                          height: 18,
                          borderRadius: "4px",
                          display: "inline-flex",
                          alignItems: "center",
                          justifyContent: "center",
                          typography: "s3",
                          fontWeight: 600,
                          fontVariantNumeric: "tabular-nums",
                          color: gapTally.blocking
                            ? "status.danger.fg"
                            : "text.secondary",
                          bgcolor: (t) =>
                            gapTally.blocking
                              ? t.palette.status.danger.bg
                              : t.palette.action.hover,
                        }}
                      >
                        {openGaps}
                      </Box>
                    </>
                  )}
                </Button>
              </Tooltip>
              {!runInSelectionBar && (
                <>
                  {/* RL training (Nikhil, 8 Dec): the setup steps in a
                      drawer; the runs are in Runs › Training runs. Not on
                      voice environments. A green dot while a run is live. */}
                  {rlTab && !firstBuildOpen && (
                    <Button
                      variant="outlined"
                      size="small"
                      onClick={() => setRlSetup(true)}
                      startIcon={
                        <Iconify icon="solar:cpu-bolt-linear" width={16} />
                      }
                      endIcon={
                        rlLive > 0 ? (
                          <Box
                            component="span"
                            aria-label="Training run live"
                            sx={{
                              width: 6,
                              height: 6,
                              borderRadius: "50%",
                              bgcolor: "status.success.fg",
                            }}
                          />
                        ) : null
                      }
                      sx={{
                        color: "text.primary",
                        borderColor: "divider",
                        whiteSpace: "nowrap",
                        flexShrink: 0,
                      }}
                    >
                      RL training
                    </Button>
                  )}
                  {/* Who the run leaves out is said in the Run tooltip, and
                      Needs input carries the count — the header doesn't
                      grow a caption. */}
                  {/* One button: Run, with its menu as the end of the same shape. */}
                  <Box
                    sx={{
                      display: "inline-flex",
                      alignItems: "stretch",
                      flexShrink: 0,
                    }}
                  >
                    <Tooltip title={runMenu ? "" : runTip} arrow>
                      <span style={{ display: "inline-flex" }}>
                        <Button
                          variant="contained"
                          color="primary"
                          size="small"
                          disabled={!runEnabled}
                          aria-haspopup="menu"
                          onClick={(e) => setRunMenu(e.currentTarget)}
                          startIcon={
                            <Iconify icon="solar:play-bold" width={16} />
                          }
                          endIcon={
                            <Iconify
                              icon="solar:alt-arrow-down-linear"
                              width={14}
                            />
                          }
                          sx={{ whiteSpace: "nowrap" }}
                        >
                          {runLabel}
                        </Button>
                      </span>
                    </Tooltip>
                  </Box>
                  {/* Run asks where: here, or from code (the same run as a
                      command) — and offers more environments below. */}
                  {(() => {
                    const runHere = () => {
                      setRunMenu(null);
                      setGroupAnchor(null);
                      const sel = scenarioSelection?.ids || [];
                      /* Run anyway: the scenarios resting on an open or skipped
                         optional gap sit out (gapCover.attribution says which gap). */
                      const covered =
                        partial && !sel.length && !groupWith.length
                          ? (plan?.run || [])
                              .map((sc) => sc.id)
                              .filter((id) => !gapCover.attribution[id])
                          : null;
                      startRun(
                        sel.length > 0
                          ? sel
                          : covered?.length
                            ? covered
                            : undefined,
                        headerTrials,
                        { also: groupWith },
                      );
                    };
                    const cancelGroup = () => {
                      setAlsoRunIn(groupBefore);
                      setGroupAnchor(null);
                    };
                    const RUN_WAYS = [
                      {
                        id: "here",
                        icon: "solar:play-circle-linear",
                        title: "Run here",
                        body: "Starts now — you watch it here, and it lands in Runs.",
                        onClick: runHere,
                      },
                      /* A group is a playlist of scenarios — run exactly what it selects. */
                      ...(orgGroupsOf(envState).length
                        ? [
                            {
                              id: "group",
                              icon: "solar:folder-2-linear",
                              title: "Run a group",
                              body: `${orgGroupsOf(envState)
                                .slice(0, 2)
                                .map((g) => g.name)
                                .join(
                                  ", ",
                                )}${orgGroupsOf(envState).length > 2 ? "…" : ""} — the scenarios each group selects.`,
                              onClick: () => {
                                setGroupRunAnchor(runMenu);
                                setRunMenu(null);
                              },
                            },
                          ]
                        : []),
                      {
                        id: "code",
                        icon: "solar:code-linear",
                        title: "Run from code",
                        body: "The same run from your terminal, Python or CI — copy the command with these scenarios, repeats and limit.",
                        onClick: () => {
                          setRunMenu(null);
                          setCodeOpen("cli");
                        },
                      },
                    ];
                    return (
                      <>
                        <Menu
                          anchorEl={runMenu}
                          open={!!runMenu}
                          onClose={() => setRunMenu(null)}
                          anchorOrigin={{
                            vertical: "bottom",
                            horizontal: "right",
                          }}
                          transformOrigin={{
                            vertical: "top",
                            horizontal: "right",
                          }}
                          slotProps={{
                            paper: { sx: { width: 360, mt: 0.5, p: 0.5 } },
                          }}
                        >
                          {RUN_WAYS.map((w) => (
                            <MenuItem
                              key={w.id}
                              onClick={w.onClick}
                              sx={{
                                alignItems: "flex-start",
                                gap: 1.5,
                                p: 1.25,
                                borderRadius: 1,
                                whiteSpace: "normal",
                              }}
                            >
                              <Iconify
                                icon={w.icon}
                                width={20}
                                sx={{
                                  mt: 0.25,
                                  color: "text.secondary",
                                  flexShrink: 0,
                                }}
                              />
                              <Box sx={{ minWidth: 0 }}>
                                <Typography
                                  sx={{ typography: "s1", fontWeight: 600 }}
                                >
                                  {w.title}
                                </Typography>
                                <Typography
                                  sx={{
                                    typography: "s2",
                                    color: "text.secondary",
                                  }}
                                >
                                  {w.body}
                                </Typography>
                              </Box>
                            </MenuItem>
                          ))}
                          {showRunMenu && (
                            <MenuItem
                              onClick={() => {
                                setGroupBefore(alsoRunIn);
                                setGroupAnchor(runMenu);
                                setRunMenu(null);
                              }}
                              sx={{
                                alignItems: "flex-start",
                                gap: 1.5,
                                p: 1.25,
                                borderRadius: 1,
                                whiteSpace: "normal",
                              }}
                            >
                              <Iconify
                                icon="solar:layers-linear"
                                width={20}
                                sx={{
                                  mt: 0.25,
                                  color: "text.secondary",
                                  flexShrink: 0,
                                }}
                              />
                              <Box sx={{ minWidth: 0, flex: 1 }}>
                                <Typography
                                  sx={{ typography: "s1", fontWeight: 600 }}
                                >
                                  Run in more environments
                                </Typography>
                                <Typography
                                  sx={{
                                    typography: "s2",
                                    color: "text.secondary",
                                  }}
                                >
                                  {alsoRunIn.length
                                    ? `${alsoRunIn.length} picked — a change can fix one environment and break another.`
                                    : `${runGroup.candidates.length} other environment${runGroup.candidates.length === 1 ? "" : "s"} test this agent — a change can fix one and break another.`}
                                </Typography>
                              </Box>
                              <Iconify
                                icon="solar:alt-arrow-right-linear"
                                width={16}
                                sx={{
                                  mt: 0.5,
                                  color: "text.tertiary",
                                  flexShrink: 0,
                                }}
                              />
                            </MenuItem>
                          )}
                        </Menu>
                        {/* Pick the other environments, then run them with this
                      one — each its own run, read side by side. */}
                        <Popover
                          open={!!groupAnchor}
                          anchorEl={groupAnchor}
                          onClose={cancelGroup}
                          anchorOrigin={{
                            vertical: "bottom",
                            horizontal: "right",
                          }}
                          transformOrigin={{
                            vertical: "top",
                            horizontal: "right",
                          }}
                          slotProps={{ paper: { sx: { width: 360, mt: 0.5 } } }}
                        >
                          <Box
                            sx={{
                              px: 2,
                              py: 1.5,
                              borderBottom: "1px solid",
                              borderColor: "divider",
                            }}
                          >
                            <Typography
                              sx={{ typography: "s1", fontWeight: 600 }}
                            >
                              Run in more environments
                            </Typography>
                            <Typography
                              sx={{
                                typography: "s3",
                                color: "text.tertiary",
                                mt: 0.25,
                              }}
                            >
                              The same agent version in each — one run per
                              environment, started together and read side by
                              side. Each costs what its own run would.
                            </Typography>
                          </Box>
                          <Box
                            sx={{
                              px: 2,
                              py: 1.5,
                              maxHeight: 280,
                              overflowY: "auto",
                            }}
                          >
                            <AlsoRunIn
                              variant="inline"
                              hideLabel
                              candidates={runGroup.candidates}
                              value={alsoRunIn}
                              onChange={setAlsoRunIn}
                            />
                          </Box>
                          <Stack
                            direction="row"
                            alignItems="center"
                            spacing={1}
                            sx={{
                              px: 2,
                              py: 1.25,
                              borderTop: "1px solid",
                              borderColor: "divider",
                            }}
                          >
                            <Typography
                              sx={{
                                typography: "s3",
                                color: "text.tertiary",
                                flex: 1,
                              }}
                            >
                              {alsoRunIn.length
                                ? `${alsoRunIn.length + 1} runs, side by side`
                                : "Pick at least one"}
                            </Typography>
                            <Button
                              size="small"
                              onClick={cancelGroup}
                              sx={{ color: "text.secondary" }}
                            >
                              Cancel
                            </Button>
                            <Button
                              size="small"
                              variant="contained"
                              color="primary"
                              disabled={!groupWith.length}
                              onClick={runHere}
                              startIcon={
                                <Iconify icon="solar:play-bold" width={14} />
                              }
                            >
                              {`Run in ${groupWith.length + 1}`}
                            </Button>
                          </Stack>
                        </Popover>
                      </>
                    );
                  })()}
                </>
              )}
            </Stack>
          );
        })()}

        {/* A locked catalogue template isn't the user's to delete — its way
            out is Fork. An adopted copy is theirs, so it can be deleted. */}
        {!isSeededTemplate && (
          <>
            <Tooltip arrow title="More actions">
              <IconButton
                size="small"
                aria-label="More actions"
                onClick={(e) => setActionsAnchor(e.currentTarget)}
                sx={{ color: "text.tertiary" }}
              >
                <Iconify icon="solar:menu-dots-bold" width={20} />
              </IconButton>
            </Tooltip>
            <Menu
              anchorEl={actionsAnchor}
              open={!!actionsAnchor}
              onClose={() => setActionsAnchor(null)}
              anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
              transformOrigin={{ vertical: "top", horizontal: "right" }}
              slotProps={{ paper: { sx: { minWidth: 260, mt: 0.5 } } }}
            >
              {[
                lastBuild && {
                  id: "log",
                  icon: "solar:document-text-linear",
                  label: "Build log",
                  hint: "What the last build ran",
                  meta: lastBuild.shownLabel || lastBuild.label,
                  onClick: () => setBuildLogOpen(true),
                },
                {
                  id: "copy",
                  icon: "solar:copy-linear",
                  label: "Make a copy",
                  hint: "Edit freely; the original stays",
                  onClick: () => setCopyOpen({}),
                },
                {
                  id: "try",
                  icon: "solar:play-circle-linear",
                  label: "Try the tools",
                  hint: "Call them yourself; nothing is scored",
                  onClick: () =>
                    navigate(
                      `${paths.dashboard.simulate.environmentStep(envId, "world")}?sandbox=1`,
                    ),
                },
                !releaseUpdateOf(env, envState) &&
                  releaseUpdateOf(env, envState, { includeSkipped: true }) && {
                    id: "review",
                    icon: "solar:refresh-linear",
                    label: `Review release ${releaseUpdateOf(env, envState, { includeSkipped: true }).to}`,
                    hint: "The update you skipped",
                    onClick: () => setReviewOpen(true),
                  },
                "divider",
                canSaveTemplate(env, envState) && {
                  id: "template",
                  icon: "solar:clipboard-add-linear",
                  label: templateOfEnv(state.envTemplates, env.id)
                    ? "Update template"
                    : "Save as a template",
                  hint: "Start new environments from it",
                  onClick: () => setTemplateOpen(true),
                },
                {
                  id: "package",
                  icon: "solar:box-linear",
                  label: "Save as a release",
                  hint: "Other agents run the same tasks",
                  onClick: () => setCodeOpen("package"),
                },
                "divider",
                {
                  id: "delete",
                  icon: "solar:trash-bin-trash-linear",
                  label: "Delete environment",
                  danger: true,
                  onClick: () => setConfirmDelete(env),
                },
              ]
                .filter(Boolean)
                .map((m, i) =>
                  m === "divider" ? (
                    <Divider key={`d${i}`} sx={{ my: 0.5 }} />
                  ) : (
                    <MenuItem
                      key={m.id}
                      onClick={() => {
                        setActionsAnchor(null);
                        m.onClick();
                      }}
                      sx={{
                        gap: 1,
                        py: 0.75,
                        alignItems: "flex-start",
                        ...(m.danger && { color: "status.danger.fg" }),
                      }}
                    >
                      <Iconify
                        icon={m.icon}
                        width={16}
                        sx={{
                          flexShrink: 0,
                          mt: "2px",
                          color: m.danger ? "inherit" : "text.secondary",
                        }}
                      />
                      <Box sx={{ flex: 1, minWidth: 0 }}>
                        <Stack
                          direction="row"
                          alignItems="baseline"
                          spacing={1}
                        >
                          <Typography
                            sx={{
                              typography: "s2",
                              fontWeight: 500,
                              color: "inherit",
                              flex: 1,
                            }}
                          >
                            {m.label}
                          </Typography>
                          {m.meta && (
                            <Typography
                              sx={{ typography: "s3", color: "text.tertiary" }}
                            >
                              {m.meta}
                            </Typography>
                          )}
                        </Stack>
                        {m.hint && (
                          <Typography
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            {m.hint}
                          </Typography>
                        )}
                      </Box>
                    </MenuItem>
                  ),
                )}
            </Menu>
          </>
        )}
        {reviewOpen &&
          (() => {
            const update = releaseUpdateOf(env, envState, {
              includeSkipped: true,
            });
            if (!update) return null;
            const review = releaseReviewOf(env, envState, update);
            return (
              <ReviewUpdateDialog
                env={env}
                update={update}
                review={review}
                onClose={() => setReviewOpen(false)}
                onSkip={() => {
                  patch(skipReleasePatch(envState, update));
                  setReviewOpen(false);
                  enqueueSnackbar(
                    `Release ${update.to} skipped — review it any time from the ⋯ menu.`,
                    { variant: "info" },
                  );
                }}
                onApply={() => {
                  const done = applyReleasePatch(env, envState, update, review);
                  dispatch({
                    type: "patchEnvironment",
                    envId: env.id,
                    patch: done.envPatch,
                  });
                  patch(done.statePatch);
                  setReviewOpen(false);
                  enqueueSnackbar(
                    `Release ${update.to} applied as environment ${done.label}${review.recheck.length ? ` — ${review.recheck.length} scenario${review.recheck.length === 1 ? "" : "s"} to re-check` : ""}. Earlier runs stay on their version.`,
                    { variant: "success" },
                  );
                }}
              />
            );
          })()}
        <LogsDrawer
          open={buildLogOpen}
          onClose={() => setBuildLogOpen(false)}
          log={buildLog}
          subtitle={
            buildLog?.live
              ? "Live while it builds"
              : "The last build of this environment"
          }
        />
        <MakeCopyDialog
          open={!!copyOpen}
          env={env}
          envState={envState}
          version={copyOpen?.version || null}
          selectedIds={scenarioSelection?.ids || []}
          onClose={() => setCopyOpen(null)}
          onCreate={(o) => forkEnvironment(o)}
        />
        <SaveTemplateDialog
          open={templateOpen}
          env={env}
          envState={envState}
          onClose={() => setTemplateOpen(false)}
        />
        <DeleteEnvironmentDialog
          env={confirmDelete}
          onCancel={() => setConfirmDelete(null)}
          onConfirm={deleteEnvironment}
        />
        {(() => {
          const pending = pendingEnvChanges(envState);
          const cost = pendingCostOf(env, envState);
          const savedLabel =
            currentEnvSnapshot(env, envState)?.envLabel ||
            currentEnvVersion(env, envState)?.label;
          const choose = (saveFirst) => {
            const req = draftAsk;
            setDraftAsk(null);
            if (!req) return;
            const run = () =>
              runNow(req.scenarioIds, req.trials, {
                also: req.also,
                saved: true,
              });
            /* Saving needs every change accepted or rejected first: the
               review opens, and the run starts once it's saved. */
            if (saveFirst && reviewCountsOf(pending).undecided)
              reviewThenRun(run);
            else if (saveFirst) requestSave(run);
            else run();
          };
          return (
            <ConfirmDialog
              open={!!draftAsk}
              onClose={() => setDraftAsk(null)}
              title="Which version should this run use?"
              content={
                <Stack spacing={1.25}>
                  <Typography
                    sx={{ typography: "s2", color: "text.secondary" }}
                  >
                    {`Runs use a saved version. ${pending.length} unsaved edit${pending.length === 1 ? "" : "s"} since environment ${savedLabel}:`}
                  </Typography>
                  <Box
                    sx={{
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                      maxHeight: 180,
                      overflowY: "auto",
                    }}
                  >
                    {pending.map((c, i) => (
                      <Stack
                        key={`${c.kind}-${c.at || i}`}
                        direction="row"
                        spacing={1.25}
                        sx={{
                          px: 1.25,
                          py: 0.75,
                          "& + &": {
                            borderTop: "1px solid",
                            borderColor: "divider",
                          },
                        }}
                      >
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            width: 96,
                            flexShrink: 0,
                          }}
                        >
                          {envChangeLabel(c.kind)}
                        </Typography>
                        <Typography sx={{ typography: "s3", flex: 1 }}>
                          {c.detail || envChangeLabel(c.kind)}
                        </Typography>
                      </Stack>
                    ))}
                  </Box>
                  {cost?.comparability && (
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {`Saving makes environment ${cost.label}. ${cost.comparability}`}
                    </Typography>
                  )}
                </Stack>
              }
              action={
                <>
                  <Button
                    size="small"
                    variant="outlined"
                    onClick={() => choose(false)}
                    sx={{ color: "text.primary", borderColor: "divider" }}
                  >
                    {`Run environment ${savedLabel}`}
                  </Button>
                  {/* Validate holds only Save: the saved version can still run. */}
                  <Tooltip
                    arrow
                    title={
                      validatingNow && !reviewCountsOf(pending).undecided
                        ? validatingSaveBlock(validatingNow)
                        : ""
                    }
                  >
                    <span>
                      <Button
                        size="small"
                        variant="contained"
                        color="primary"
                        disabled={
                          !!validatingNow && !reviewCountsOf(pending).undecided
                        }
                        onClick={() => choose(true)}
                      >
                        {reviewCountsOf(pending).undecided
                          ? "Review the edits first"
                          : `Save as ${cost?.label || "new version"} and run`}
                      </Button>
                    </span>
                  </Tooltip>
                </>
              }
            />
          );
        })()}
        <Menu
          anchorEl={groupRunAnchor}
          open={!!groupRunAnchor}
          onClose={() => setGroupRunAnchor(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
          slotProps={{ paper: { sx: { width: 320, mt: 0.5 } } }}
        >
          {orgGroupsOf(envState).map((g) => {
            const plan = groupRunPlanOf(g, envState.scenarios);
            return (
              <MenuItem
                key={g.id}
                disabled={!plan.run.length}
                onClick={() => {
                  setGroupRunAnchor(null);
                  runNow(plan.run, headerTrials);
                }}
                sx={{ display: "block", whiteSpace: "normal" }}
              >
                <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                  {g.name}
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  {`${g.ids.length} scenario${g.ids.length === 1 ? "" : "s"}${plan.left.length ? ` · ${plan.left.length} archived, blocked or proposed sit out` : ""} — the run plan shows the rest`}
                </Typography>
              </MenuItem>
            );
          })}
        </Menu>
        <SaveClashDialog
          open={!!clashReq && !!clash}
          save={clash}
          envState={envState}
          onClose={() => setClashReq(null)}
          onKeepTheirs={() => {
            const after = clashReq?.after;
            setClashReq(null);
            patch(keepTheirsPatch(env, envState, clash));
            after?.();
          }}
          onSaveBoth={(pick) => {
            const after = clashReq?.after;
            setClashReq(null);
            patch(
              saveBothPatch(env, envState, clash, pick, {
                note: clashReq?.note,
              }),
            );
            after?.();
          }}
          onSaveCopy={() => {
            setClashReq(null);
            /* The copy takes your edits; this environment takes theirs. */
            forkEnvironment();
            patch(keepTheirsPatch(env, envState, clash));
          }}
        />
        <RunPlanDialog
          open={!!runPlanReq}
          onClose={() => setRunPlanReq(null)}
          onStart={startPlannedRun}
          env={env}
          envState={envState}
          patch={patch}
          initialAgentKey={runPlanReq?.useAgent || null}
          agentChoices={
            runPlanReq && !runPlanReq.continues && !runPlanReq.snapshot
              ? runAgentChoices
              : []
          }
          suites={
            runPlanReq && !runPlanReq.continues && !runPlanReq.snapshot
              ? orgGroupsOf(envState).filter((g) => g.ids?.length)
              : []
          }
          envLabel={currentEnvVersion(env, envState)?.label}
          scenarioCount={runPlanReq?.scenarioIds?.length || meteredScenarios}
          scopeNote={
            runPlanReq?.scenarioIds?.length &&
            runPlanReq.scenarioIds.length ===
              (scenarioSelection?.ids?.length || 0)
              ? `${runPlanReq.scenarioIds.length} selected`
              : `${runPlanReq?.scenarioIds?.length || meteredScenarios} ready to run`
          }
          initialAttempts={Number(runPlanReq?.trials) || 3}
          versionOptions={versionOptionsOf(
            envState,
            agentVersions(envState),
            envId,
          )}
          evals={(envState.evals || []).map(resolveEval).filter(Boolean)}
          suggestedEvals={suggestedEvalsOf(env, envState)}
          canAddEvals={!readOnlyEnv}
          runLocation={envState?.agent?.values?.runLocation || null}
          parallel={parallelOf(envState)}
          missingRate={missingRate}
          alsoCount={runPlanReq?.also?.length || 0}
          initialVersion={runPlanReq?.agent}
          alsoScopes={alsoScopes}
          envVersionOptions={
            runPlanReq && !runPlanReq.continues && !runPlanReq.snapshot
              ? environmentVersions(env, envState).map((v) => ({
                  label: v.label,
                  current: v.current,
                }))
              : []
          }
          breakdownOf={(v) =>
            scopeBreakdownOf(
              worldEnv,
              { ...envState, activeEnvVersion: v },
              {
                plan: runPlan(worldEnv, envState, { envVersion: v }),
                gaps: allGaps,
                agentLabel: runPlanReq?.agent || null,
              },
            )
          }
          breakdown={
            runPlanReq && !runPlanReq.continues && !runPlanReq.snapshot
              ? scopeBreakdownOf(worldEnv, envState, {
                  plan,
                  gaps: allGaps,
                  /* A full Run passes its own scope — that's no selection. */
                  only:
                    runPlanReq.scenarioIds?.length &&
                    !(
                      runPlanReq.scenarioIds.length === scope.ids.length &&
                      scope.ids.every((id) =>
                        runPlanReq.scenarioIds.includes(id),
                      )
                    )
                      ? runPlanReq.scenarioIds
                      : null,
                  agentLabel: runPlanReq.agent || null,
                })
              : null
          }
          /* Ready to run for the agent picked in the plan: this
             environment's own, or another compatible one (the pair). */
          compatOf={
            runPlanReq && !runPlanReq.continues && !runPlanReq.snapshot
              ? (
                  key,
                  { version = null, ids = null, envVersion = null } = {},
                ) => {
                  const other =
                    key && key !== agentKey
                      ? connectedAgents.find((a) => a.key === key)
                      : null;
                  return compatibilityOf({
                    env: worldEnv,
                    /* An older environment version picked in the plan. */
                    envState: envVersion
                      ? { ...envState, activeEnvVersion: envVersion }
                      : envState,
                    agent: other || {
                      ...envState.agent,
                      values: {
                        ...(envState.agent?.values || {}),
                        ...(connectedAgent?.values || {}),
                      },
                    },
                    scenarioIds: ids || runPlanReq.scenarioIds,
                    agentVersion: version,
                    ownAgent: !other,
                  });
                }
              : null
          }
          fixKitOf={fixKitOf}
          onFixInBuilder={fixInBuilderChat}
          canCheckCompat={(key) => {
            const a =
              key && key !== agentKey
                ? connectedAgents.find((x) => x.key === key)
                : connectedAgent;
            return !!a && pairCheckable(a);
          }}
          /* Fix on a capability opens its repair on the agent; otherwise its
             Capabilities tab for this world. */
          onCheckCompat={(key) =>
            key && key !== agentKey
              ? runCapsCheck(
                  connectedAgents.find((x) => x.key === key),
                  key,
                )
              : runCapsCheck()
          }
          checkingCompat={capsChecking}
          onRepairCompat={(row, key = agentKey) => {
            /* A bigger repair is done on the agent; its back button returns
               to this run plan, with the same scenarios and attempts. */
            navigate(
              row?.fixId
                ? `${paths.dashboard.agents}/connected/${agentIdOf(key)}?tab=connections&fix=${encodeURIComponent(row.fixId)}`
                : `${paths.dashboard.agents}/connected/${agentIdOf(key)}?tab=${row?.repair === "agent" ? "definition" : "connections"}`,
              {
                state: {
                  from: "environment",
                  envId,
                  envName: env?.name,
                  back: runPlanHref(envId, {
                    only: runPlanReq?.scenarioIds,
                    trials: runPlanReq?.trials,
                    agent: runPlanReq?.agent,
                  }),
                  backLabel: "Back to run plan",
                },
              },
            );
          }}
          seedFrom={
            runPlanReq?.snapshot
              ? `run ${(envState.runs || []).find((r) => r.id === runPlanReq.snapshot)?.ordinal ?? ""}`.trim()
              : null
          }
          scopeLead={
            runPlanReq?.continues
              ? (() => {
                  /* A retry is a linked attempt of the run it continues. */
                  const src = (envState.runs || []).find(
                    (r) => r.id === runPlanReq.continues,
                  );
                  return `Attempt ${(src?.attempts || []).length + 2} of run ${src?.ordinal ?? ""} — only the scenarios ${src?.status === "interrupted" ? "that were interrupted" : "its limit stopped from starting"}. Finished ones aren't charged again.`;
                })()
              : runPlanReq?.toolReplay
                ? `Recorded-tool replay of run ${(envState.runs || []).find((r) => r.id === runPlanReq.toolReplay)?.ordinal ?? ""} — the agent runs again and every tool answers what it returned then.`
                : runPlanReq?.snapshot
                  ? "Runs again on the same versions — a new run, charged as its own."
                  : null
          }
        />
        {/* Every environment has it, as on dev; a voice one has no
            Training runs tab, so its footer opens Runs. */}
        <RlTrainingDrawer
          open={rlSetupOpen}
          onClose={() => setRlSetup(false)}
          env={worldEnv}
          envState={envState}
          patch={rlPatch}
          onGo={go}
          onSeeRuns={() => {
            setRlSetup(false);
            go(rlTab ? "rl-training" : "runs");
          }}
        />
        <RunFromCodeDrawer
          open={!!codeOpen}
          initialTab={codeOpen || "cli"}
          budget={defaultRunCap(codeEstimate)}
          estimate={codeEstimate}
          onClose={() => setCodeOpen(null)}
          env={env}
          agentName={currentAgentVersion(envState)?.label}
          repeats={Number(headerTrials) || 3}
          parallel={parallelOf(envState)}
          batchAt={
            runSizeOf({
              scenarios: meteredScenarios,
              repeats: headerTrials,
              surface: env.surface,
            }).over
              ? atOnceOf(envState)
              : null
          }
          managedIn={managedOf(env, envState)}
          repo={managedRepoOf(env, envState)}
          onPulled={() => patch?.({ managedIn: "code" })}
        />
        <ToolSafetyDialog
          open={safetyOpen && !!connectedAgent}
          agentName={agentName}
          tools={connectedAgent ? foundValuesOf(connectedAgent).tools : []}
          marked={connectedAgent?.values?.neverRunForReal || null}
          onClose={() => setSafetyOpen(false)}
          onSave={(never) => {
            setAgentValues(agentKey, {
              neverRunForReal: never,
              toolSafetyAt: new Date().toISOString(),
              runMode: "live",
            });
            setSafetyOpen(false);
            enqueueSnackbar(
              `${agentName} runs live — ${never.length} ${never.length === 1 ? "tool is" : "tools are"} never called for real.`,
              { variant: "success" },
            );
          }}
        />
        <SideDrawer
          open={foundOpen}
          onClose={() => setFoundOpen(false)}
          width={{ xs: "100%", md: 640 }}
        >
          {foundOpen && connectedAgent && (
            <Stack sx={{ height: "100%" }}>
              <Stack
                direction="row"
                alignItems="center"
                gap={1}
                sx={{
                  px: 2.5,
                  py: 1.75,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Box sx={{ flex: 1, minWidth: 0 }}>
                  <Typography sx={{ typography: "m3", fontWeight: 600 }}>
                    Check what we found
                  </Typography>
                  <Typography
                    noWrap
                    sx={{ typography: "s3", color: "text.tertiary" }}
                  >
                    {`${agentName} · confirm it once and every environment testing it can run`}
                  </Typography>
                </Box>
                <IconButton
                  size="small"
                  aria-label="Close"
                  onClick={() => setFoundOpen(false)}
                >
                  <Iconify icon="solar:close-linear" width={18} />
                </IconButton>
              </Stack>
              <Box sx={{ p: 2.5, flex: 1, minHeight: 0, overflowY: "auto" }}>
                <AgentFoundReview
                  agent={connectedAgent}
                  onCancel={() => setFoundOpen(false)}
                  onSave={(valuesPatch, message) => {
                    setAgentValues(agentKey, valuesPatch);
                    setFoundOpen(false);
                    if (message)
                      enqueueSnackbar(message, { variant: "success" });
                  }}
                />
              </Box>
            </Stack>
          )}
        </SideDrawer>
        <SideDrawer
          open={settingsOpen}
          onClose={() => {
            setSettingsOpen(false);
            /* Drop an old /settings link so a refresh doesn't reopen it. */
            if (step === "settings") go("overview");
          }}
          width={{ xs: "100%", md: 640 }}
        >
          {settingsOpen && (
            <Stack sx={{ height: "100%" }}>
              <Stack
                direction="row"
                alignItems="center"
                gap={1}
                sx={{
                  px: 2.5,
                  py: 1.75,
                  borderBottom: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography sx={{ flex: 1, typography: "m3", fontWeight: 600 }}>
                  Settings
                </Typography>
                <IconButton
                  size="small"
                  aria-label="Close"
                  onClick={() => {
                    setSettingsOpen(false);
                    if (step === "settings") go("overview");
                  }}
                >
                  <Iconify icon="solar:close-linear" width={18} />
                </IconButton>
              </Stack>
              <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
                <SettingsPanel
                  env={worldEnv}
                  envState={envState}
                  patch={patch}
                  locked={readOnlyEnv}
                  runMode={
                    runModeSwitch
                      ? {
                          current:
                            runModeSwitch.to === "live" ? "sealed" : "live",
                          onSwitch: switchRunMode,
                        }
                      : null
                  }
                  onFork={() => setCopyOpen({})}
                  onDelete={
                    isSeededTemplate ? undefined : () => setConfirmDelete(env)
                  }
                />
              </Box>
            </Stack>
          )}
        </SideDrawer>
        <SideDrawer
          open={inbox.open}
          onClose={() => setInbox({ open: false, focus: null })}
          width={{ xs: "100%", md: 640 }}
        >
          {inbox.open && (
            <SetupGapsPanel
              env={worldEnv}
              envState={envState}
              /* Read-only while viewing an older version: answers and rebuilds
                 belong to the version in use. */
              patch={readOnlyEnv || viewingOlder ? null : patch}
              onGo={go}
              focusId={inbox.focus}
              onClose={() => setInbox({ open: false, focus: null })}
            />
          )}
        </SideDrawer>
      </Stack>

      {/*
        Template lock banner — a neutral bordered strip: the lock, what it
        means, and the way out. The state is in the words, not a tint.
      */}
      {/* Left at Review design: the same proposal waits here. Approving
          finishes the build; nothing was built before. */}
      {env.buildStatus === "awaiting_approval" && env.repairCheck && (
        <NeedsRepairStrip
          invalid={env.repairCheck}
          affected={env.repairCheck.affected || []}
          message={env.repairCheck.message}
          onRepair={() => {
            const { missing, orphanRows } = env.repairCheck;
            approveDesign({
              ...env,
              seed: {
                ...env.seed,
                tables: [
                  ...(env.seed?.tables || []),
                  {
                    name: missing,
                    rows: Math.max(20, orphanRows * 4),
                    note: `added so ${env.repairCheck.table} resolves`,
                  },
                ],
              },
            });
          }}
          onRemove={() =>
            approveDesign({
              ...env,
              seed: {
                ...env.seed,
                tables: (env.seed?.tables || []).filter(
                  (t) => t.name !== env.repairCheck.table,
                ),
              },
            })
          }
        />
      )}
      {/* Built from scratch: the build is checked, then saved as a private
          release before an agent is connected (builder.md §5). */}
      {unsavedFirst && (
        <SaveFirstRelease
          env={env}
          envState={envState}
          label={envState.activeEnvVersion || "v1"}
          onSave={() => {
            dispatch({
              type: "patchEnvironment",
              envId: env.id,
              patch: { releaseSavedAt: new Date().toISOString() },
            });
            /* The "built — review and save" notice has done its job. */
            closeSnackbar();
            enqueueSnackbar(
              envState.agent
                ? `Saved environment ${envState.activeEnvVersion || "v1"} — private to this workspace. Run setup checks it's ready for ${envState.agent.name}.`
                : `Saved environment ${envState.activeEnvVersion || "v1"}. Connect your agent from Overview to run it.`,
              { variant: "success" },
            );
          }}
          /* Save, then the same Connect agent picker Overview's button opens.
               Built from an agent, it's already bound — no connect step. */
          onSaveAndConnect={
            envState.agent
              ? undefined
              : () => {
                  dispatch({
                    type: "patchEnvironment",
                    envId: env.id,
                    patch: { releaseSavedAt: new Date().toISOString() },
                  });
                  /* The "built — review and save" notice has done its job. */
                  closeSnackbar();
                  enqueueSnackbar(
                    `Saved environment ${envState.activeEnvVersion || "v1"} — private to this workspace. Connect your agent to run it.`,
                    { variant: "success" },
                  );
                  navigate(
                    `${paths.dashboard.simulate.environmentStep(envId, "overview")}?connect=agent`,
                  );
                  setConnectKey((k) => k + 1);
                }
          }
        />
      )}
      <VersionBuildStrip
        env={env}
        envState={envState}
        patch={patch}
        onGo={go}
        onRetry={gates.canEdit ? retryStoppedBuild : undefined}
        onFix={gates.canEdit ? fixStoppedBuild : undefined}
        onOpenLogs={() => setBuildLogOpen(true)}
      />
      {(readOnlyEnv || (ownEnv && !!lockedRelease)) && (
        <Box sx={{ px: 2, pt: 1.5, flexShrink: 0 }}>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            sx={{
              px: 2,
              py: 1.25,
              borderRadius: "8px",
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Iconify
              icon="solar:lock-keyhole-linear"
              width={16}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />

            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography
                sx={{
                  typography: "s2",
                  fontWeight: 600,
                  color: "text.primary",
                  mb: 0.25,
                }}
              >
                {lockedRelease
                  ? ownEnv
                    ? `Locked release ${envLabelOf(env, envState, lockedRelease.version)} · Edits make a new version; release ${envLabelOf(env, envState, lockedRelease.version)} stays locked.`
                    : `Locked release ${envLabelOf(env, envState, lockedRelease.version)}`
                  : "You're viewing a template"}
              </Typography>
              {!(lockedRelease && ownEnv) && (
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  {lockedRelease
                    ? "Tasks, splits and the scorer are frozen. Run it as-is, or copy it to edit (the copy isn't comparable)."
                    : "Scenarios, evaluations, contract and agent are read-only. Run as-is, or fork to make changes."}
                </Typography>
              )}
            </Box>

            {!ownEnv && (
              <Button
                variant="outlined"
                size="small"
                onClick={() => setCopyOpen({})}
                startIcon={<Iconify icon="solar:copy-linear" width={14} />}
                sx={{
                  color: "text.primary",
                  borderColor: "divider",
                  flexShrink: 0,
                }}
              >
                {lockedRelease ? "Copy to edit" : "Fork to edit"}
              </Button>
            )}
          </Stack>
        </Box>
      )}

      {/*
        System banners: things that change what any panel below means.
        Building = the derivation is still in flight; the panels show
        loading and this banner explains why. Off-latest = the user has
        pinned an older env version to work off; the amber pin in the
        header is the control, this is the reminder so an hour of edits
        doesn't run against the wrong world.
      */}
      <SystemBanners env={env} envState={envState} patch={patch} />
      {/* The run pre-check: a refusal holds Run until the estimate fits;
          a budget warning lets it go and says so quietly. */}
      {/* Built from an Error Feed issue's Fix: the way back to it. */}
      <IssueReturnBanner envId={env.id} />
      {/* A private copy whose source saved a newer version: review it. */}
      <PrivateUpdateBanner
        update={privateUpdateOf(env, envState, state)}
        onTake={() => {
          const u = privateUpdateOf(env, envState, state);
          if (!u) return;
          dispatch({
            type: "patchEnvironment",
            envId: env.id,
            patch: { copyOf: { ...env.copyOf, version: u.to } },
          });
        }}
        onSkip={() => {
          const u = privateUpdateOf(env, envState, state);
          if (u) patch({ privateUpdateSkipped: `${u.sourceId}@${u.to}` });
        }}
      />

      {/* ── body: rail + panel ── */}
      {/* A run is a pairing — this environment version × that agent version. */}
      {!awaitingApproval && (
        <VersionBar
          env={env}
          envState={envState}
          patch={patch}
          locked={readOnlyEnv}
          onHistory={() => go("history")}
          thenRun={!!runAfterSave}
          onReviewClose={() => setRunAfterSave(null)}
          onSave={(note) => {
            const after = runAfterSave;
            setRunAfterSave(null);
            requestSave(after, note);
          }}
        />
      )}
      {/* On Overview its own Connect card says the same thing. */}
      {nextStep &&
        !(
          activeTab === "overview" && nextStep.actionLabel === "Open Overview"
        ) && (
          <Box sx={{ px: 3, pt: 1.5 }}>
            <NextStepBanner {...nextStep} />
          </Box>
        )}
      {/* The world's release: a newer one to review, or a withdrawn/retired notice. */}
      {(() => {
        if (readOnlyEnv || viewingOlder) return null;
        const entry = catalogueOfEnv(env);
        const update = releaseUpdateOf(env, envState);
        const banner = update
          ? {
              tone: "info",
              title: `${entry.task} — release ${update.to} is out.`,
              line: `${update.notes} Nothing changes until you review it.`,
              actionLabel: "Review update",
              onAction: () => setReviewOpen(true),
            }
          : entry?.release?.status === "withdrawn"
            ? {
                title: `This world's release ${entry.release.version} was withdrawn.`,
                line: `${entry.release.note.replace(/^Withdrawn — /, "")} This environment keeps running and its runs are kept.`,
              }
            : entry?.release?.status === "retired"
              ? {
                  tone: "info",
                  title: `Release ${entry.release.version} is retired.`,
                  line: "It still runs and can be copied, but won't be updated.",
                }
              : null;
        return banner ? (
          <Box sx={{ px: 3, pt: 1.5 }}>
            <NextStepBanner {...banner} />
          </Box>
        ) : null;
      })()}

      {/* ── body: builder console (left) + tabbed panels (right) — one
            surface split by a single rule, the same as the build screen ── */}
      <Box
        sx={{
          flex: 1,
          minHeight: 0,
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            lg: builderCollapsed ? "48px 1fr" : "minmax(340px, 400px) 1fr",
          },
        }}
      >
        {builderCollapsed && (
          <BuilderRail
            running={chatRunning}
            unseen={unseenTurns}
            onExpand={() => setCollapsed(false)}
          />
        )}
        {/* The chat acts on the Scenarios selection ("Archive these"), so
            clicking or typing in it keeps the selection (ScenariosStep's
            click-away skips data-scenarios-safe). */}
        <Box
          data-scenarios-safe="builder-chat"
          sx={{
            height: "100%",
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
            /* Widths and colour set separately: a responsive "1px solid"
               shorthand resets the colour to the text colour (bright white). */
            borderStyle: "solid",
            borderWidth: 0,
            borderColor: "divider",
            borderRightWidth: { xs: 0, lg: 1 },
            borderBottomWidth: { xs: 1, lg: 0 },
            ...(builderCollapsed && { display: "none" }),
          }}
        >
          <AssistantConsole
            onCollapse={() => setCollapsed(true)}
            turns={turns}
            focusTurnId={focusTurnId}
            running={chatRunning}
            chips={chips}
            onSend={sendChat}
            onChip={sendChat}
            frozen={!envLive}
            frozenReason="Environment is still being built"
            preComposer={
              scenarioSelection.ids.length > 0 && (
                <SelectionContextChip
                  count={scenarioSelection.ids.length}
                  rows={scenarioSelection.rows}
                  onClear={clearScenarioSelection}
                />
              )
            }
          />
        </Box>

        <Box
          sx={{
            height: "100%",
            minHeight: 0,
            display: "flex",
            flexDirection: "column",
            bgcolor: "background.paper",
            overflow: "hidden",
          }}
        >
          {!designPage && (
            <Box
              sx={{
                flexShrink: 0,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Stack direction="row" alignItems="center" sx={{ px: 2.5 }}>
                <CustomTabs
                  value={activeGroup?.id ?? false}
                  onChange={(_, v) => {
                    /* Picking a tab stops the page following a first build. */
                    followBuild.current = false;
                    /* A group opens on its first view. */
                    const g = visibleGroups.find((one) => one.id === v);
                    if (g) go(g.kids[0].id);
                  }}
                  variant="scrollable"
                  scrollButtons={false}
                  /* The full-width border above draws the rail. */
                  sx={{ boxShadow: "none", flex: 1, minWidth: 0 }}
                >
                  {/* No hover hints on the rail: they fired on every pass of
                  the cursor. A red count's list opens from the count itself. */}
                  {visibleGroups.map((g) => (
                    <Tab
                      key={g.id}
                      value={g.id}
                      label={
                        <TabLabel
                          tab={g}
                          counts={counts}
                          gaps={g.kids.flatMap((t) => gapsByStep[t.id] || [])}
                          changed={g.kids.some((t) => changedTabs.has(t.id))}
                        />
                      }
                    />
                  ))}
                </CustomTabs>
                <IconButton
                  size="small"
                  aria-label="Settings"
                  aria-pressed={settingsOpen}
                  onClick={() => setSettingsOpen(true)}
                  sx={{
                    flexShrink: 0,
                    ml: 1,
                    color: settingsOpen ? "text.primary" : "text.secondary",
                    bgcolor: settingsOpen ? "action.selected" : "transparent",
                  }}
                >
                  <Iconify icon="solar:settings-linear" width={16} />
                </IconButton>
              </Stack>
            </Box>
          )}

          {/* The group's views, when it has more than one. */}
          {!designPage && activeGroup && activeGroup.kids.length > 1 && (
            <Stack
              direction="row"
              alignItems="center"
              flexWrap="wrap"
              columnGap={2}
              rowGap={1}
              sx={{ flexShrink: 0, px: 2.5, pt: 1.5, minWidth: 0 }}
            >
              <SegmentedTabs
                value={activeTab}
                onChange={(_, v) => {
                  followBuild.current = false;
                  go(v);
                }}
                aria-label={`${activeGroup.label} views`}
                sx={{ flexShrink: 0 }}
              >
                {activeGroup.kids.map((t) => (
                  <Tab
                    key={t.id}
                    value={t.id}
                    label={
                      <TabLabel
                        small
                        tab={{ ...t, label: SUB_TAB_LABEL[t.id] || t.label }}
                        counts={counts}
                        gaps={gapsByStep[t.id]}
                        changed={changedTabs.has(t.id)}
                        live={t.id === "rl-training" && rlLive > 0}
                      />
                    }
                  />
                ))}
              </SegmentedTabs>
              {/* What the two training scores mean, beside the switch. */}
              {activeTab === "rl-training" && (
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{ flex: "1 1 0", minWidth: "min(360px, 100%)" }}
                >
                  <Typography
                    noWrap
                    sx={{
                      typography: "s2",
                      color: "text.secondary",
                      minWidth: 0,
                    }}
                  >
                    {`Held-out score uses ${(lockedRelease?.splits?.test || []).length || "the"} scenarios your trainer never sees.`}
                  </Typography>
                  <TextLink
                    onClick={() => {
                      const next = new URLSearchParams(searchParams);
                      next.set("rlHelp", "grading");
                      setSearchParams(next, { replace: true });
                    }}
                    sx={{ flexShrink: 0 }}
                  >
                    How grading works
                  </TextLink>
                </Stack>
              )}
              {/* The compare picker gets its own line under the tabs, right-aligned, as dev. */}
              {activeTab === "rl-training" && (
                <Box
                  id="rl-tab-actions"
                  sx={{
                    flexBasis: "100%",
                    display: "flex",
                    justifyContent: "flex-end",
                    "&:empty": { display: "none" },
                  }}
                />
              )}
            </Stack>
          )}

          {/*
            Fall back to Overview for an unrecognised step rather than rendering
            an empty pane — a bad link should land somewhere, not nowhere.
          */}
          <Box sx={{ flex: 1, minWidth: 0, minHeight: 0, overflow: "auto" }}>
            {/* Before approval the proposal is the whole page: no tabs, no
                Overview of an environment that doesn't exist yet. */}
            {designPage ? (
              <Box>
                <DesignReview
                  page
                  onOpenChat={() => setCollapsed(false)}
                  env={env}
                  envState={envState}
                  patch={patch}
                  sources={designSourcesSummary(env, envState)}
                  onAddFiles={(files) =>
                    files?.length && addFilesToDesign(files)
                  }
                  onAddOrg={(o) => {
                    const p = addDesignOrgPatch(envState, o);
                    if (p) patch(p);
                    else
                      enqueueSnackbar(
                        `You don't have access to ${o.name}. Asked the ${o.owner} for it — you'll get a notification.`,
                        { variant: "info" },
                      );
                  }}
                  draftCount={env.builtFrom?.scenarioCount || 10}
                  /* Edits to the proposal (remove a tool, rule or person, reword a
                       rule, simulate an unsupported behavior) land on the environment
                       before anything is built. */
                  onChange={(p) => {
                    dispatch({
                      type: "patchEnvironment",
                      envId: env.id,
                      patch: p,
                    });
                    if (p.actors) patch({ actors: p.actors });
                  }}
                  question={
                    (envState.designQuestions || []).find((q) => !q.answer)
                      ?.prompt || null
                  }
                  waiting
                  parked={
                    Date.now() - (env.designPendingAt || Date.now()) >
                    DESIGN_PARK_MS
                  }
                  since={env.designPendingAt || Date.now()}
                  autoMode={getBuilderMode() === "auto"}
                  onApprove={() => approveDesign(env)}
                  onContinue={() =>
                    dispatch({
                      type: "patchEnvironment",
                      envId: env.id,
                      patch: { designPendingAt: Date.now() },
                    })
                  }
                />
              </Box>
            ) : (
              <>
                {panel === "scenarios" && (
                  <VersionChangeNote
                    env={env}
                    envState={envState}
                    kind="scenarios"
                  />
                )}
                {panel === "scenarios" ? (
                  <ScenariosStep
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    onGo={go}
                    onBuilderPrompt={sendChat}
                    onStartRun={startRun}
                    groupCandidates={runGroup.candidates}
                    locked={readOnlyEnv}
                    onFork={() => setCopyOpen({})}
                    selectionRun={{
                      repeats: headerTrials,
                      disabledReason: !runEnabled
                        ? runBlockedReason || "Not ready to run"
                        : null,
                    }}
                  />
                ) : panel === "evals" ? (
                  <EvalsStep
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    onGo={go}
                    locked={readOnlyEnv}
                    onFork={() => setCopyOpen({})}
                    repeats={Number(headerTrials) || 3}
                  />
                ) : panel === "runs" ? (
                  <RunsPanel env={worldEnv} envState={envState} onGo={go} />
                ) : panel === "improvements" ? (
                  /* The same 16px inset as the other tabs (Runs, Actors). One
                     line says what an Epoch is, so it never reads as a
                     training run (those improve a model, not your agent). */
                  <Box sx={{ p: 2 }}>
                    <Typography
                      noWrap
                      sx={{ typography: "s2", color: "text.secondary", mb: 2 }}
                    >
                      Epochs improve your agent · each one tries fixes for a
                      run&apos;s failures and checks them on held-back scenarios
                    </Typography>
                    <ImprovementSourcesList
                      env={{ envId: env.id, label: env.name }}
                    />
                  </Box>
                ) : panel === "rl-training" ? (
                  <RlTrainingView
                    key={env.id}
                    env={worldEnv}
                    envState={envState}
                    onSetup={() => setRlSetup(true)}
                  />
                ) : panel === "world" ? (
                  <WorldPanel
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    onGo={go}
                    locked={readOnlyEnv || !!viewingOlder}
                  />
                ) : panel === "contract" ? (
                  <RlContractPanel
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    onGo={go}
                    locked={readOnlyEnv || !!viewingOlder}
                    onFork={() => setCopyOpen({})}
                  />
                ) : panel === "actors" ? (
                  <ActorsPanel
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    locked={readOnlyEnv || !!viewingOlder}
                  />
                ) : panel === "history" ? (
                  <HistoryPage
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    readOnly={readOnlyEnv}
                    onCopy={(label) => setCopyOpen({ version: label })}
                  />
                ) : panel === "build" ? (
                  <BuildRecordPanel
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                  />
                ) : (
                  <OverviewPanel
                    key={connectKey}
                    env={worldEnv}
                    envState={envState}
                    patch={patch}
                    onGo={go}
                    agentConnected={!!envState.agent}
                    locked={readOnlyEnv}
                    onFork={() => setCopyOpen({})}
                    ownEnv={ownEnv}
                  />
                )}
              </>
            )}
          </Box>
        </Box>
      </Box>
      {runFitDialog}
    </Box>
  );
}

/* ── one horizontal tab's label — name + optional count + gap badge ─────── */

function TabLabel({
  tab,
  counts,
  gaps,
  changed = false,
  small = false,
  live = false,
}) {
  const count = tab.badge ? counts[tab.id] : null;
  return (
    <Stack direction="row" alignItems="center" spacing={0.75}>
      <Typography
        component="span"
        sx={{
          typography: small ? "s3" : "s2",
          ...(small && { fontWeight: "inherit" }),
          color: "inherit",
        }}
      >
        {tab.label}
      </Typography>
      {/* Part of a new version is building here, or new and not yet seen —
          the Building chip's colour. */}
      {changed && (
        <Box
          aria-label="Changed in the new version"
          sx={{
            width: 6,
            height: 6,
            borderRadius: "50%",
            flexShrink: 0,
            bgcolor: "status.discovery.solid",
          }}
        />
      )}
      {/* Something is running here right now (a training run). */}
      {live && (
        <Box
          aria-label="Running now"
          sx={{
            width: 6,
            height: 6,
            borderRadius: "50%",
            flexShrink: 0,
            bgcolor: "status.success.fg",
          }}
        />
      )}
      {count != null && count > 0 && (
        <Typography
          component="span"
          sx={{
            typography: "s3",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {count}
        </Typography>
      )}
      {/* What needs input opens from the count itself, never from the tab,
          so moving the cursor across the rail shows nothing. */}
      {gaps?.length > 0 && (
        <Tooltip
          classes={{ tooltip: "ds-hovercard" }}
          arrow
          placement="bottom"
          title={<TabHint gaps={gaps} />}
          slotProps={{ tooltip: { sx: { maxWidth: 320 } } }}
        >
          <Box
            sx={{
              display: "grid",
              placeItems: "center",
              flexShrink: 0,
              minWidth: 16,
              height: 16,
              px: "5px",
              borderRadius: "8px",
              bgcolor: "status.danger.bg",
              color: "status.danger.fg",
              typography: "s3",
              fontWeight: 600,
              lineHeight: 1,
              fontVariantNumeric: "tabular-nums",
              fontSize: 12,
            }}
          >
            {gaps.length}
          </Box>
        </Tooltip>
      )}
    </Stack>
  );
}
TabLabel.propTypes = {
  changed: PropTypes.bool,
  live: PropTypes.bool,
  small: PropTypes.bool,
  tab: PropTypes.object,
  counts: PropTypes.object,
  gaps: PropTypes.array,
};

/* What still needs input on a tab before a run — shown from its red count. */
function TabHint({ hint, gaps }) {
  if (!hint && !gaps?.length) return null;
  return (
    <Box>
      {hint && (
        <Typography sx={{ typography: "s3", color: "inherit" }}>
          {hint}
        </Typography>
      )}
      {gaps?.length > 0 && (
        <Box sx={{ mt: hint ? 0.75 : 0 }}>
          <Typography sx={{ typography: "s3", fontWeight: 600, mb: 0.375 }}>
            Answer these before you can run:
          </Typography>
          {gaps.map((g) => (
            <Typography key={g.id} sx={{ typography: "s3", opacity: 0.9 }}>
              · {g.title}
            </Typography>
          ))}
        </Box>
      )}
    </Box>
  );
}
TabHint.propTypes = { hint: PropTypes.string, gaps: PropTypes.array };

/**
 * Two banners that change how everything below reads:
 *
 *   building     — the derivation is still in flight. Panels show
 *                  loading; without this the user has no top-level
 *                  signal that "still building" is why.
 *   off-latest   — the user pinned an older env version to work from.
 *                  The amber pin in the header is the control, this is
 *                  the reminder because an hour of editing off v1 while
 *                  v3 exists is otherwise silent.
 */
/*
  The reply for a message no chat action handled. The chat never claims a
  change it didn't make: it says plainly that this can't be done from chat
  yet, and where it can.
*/
function workspaceReply(userText) {
  const t = userText.toLowerCase();
  if (/\b(drop|remove|cut|archive|delete)\b/.test(t) && /scenario/.test(t)) {
    return "I can't remove scenarios by description yet. Select them on the Scenarios tab, then ask me to archive them or use Archive there.";
  }
  if (/\b(rule|refund|escalat|policy)\b/.test(t)) {
    return "To change a rule, say which and how — “Change R2 to …”, “Add a rule: …” or “Remove rule R3”. I'll confirm before saving.";
  }
  if (/\b(eval|evals|evaluation|grader|grade|judge)\b/.test(t)) {
    return "I can add a catalogue evaluation by name, e.g. “Add a compliance judge”. For anything else, use the Evaluations tab.";
  }
  if (/\b(run|fail|failed|failing|last)\b/.test(t)) {
    return "Ask “Why did <scenario> fail?” or “Show the trace for <scenario>” and I'll answer from the latest run.";
  }
  return "I can't make that change from chat yet. I can add scenarios, edit the contract, add a catalogue evaluation, set a tool's tier or faults, and explain failures. Everything else is on the tabs.";
}

/**
 * Reply shape when the user typed a message with scenarios selected
 * on the Scenarios tab. Names the count and (up to three) row names
 * so the acknowledgment is grounded in what got edited.
 */
/**
 * Small chip that shows above the chat composer when the user has
 * scenarios selected on the Scenarios tab. Turns the input's
 * placeholder-shaped hint into an explicit "you are editing N rows"
 * status so the next send doesn't feel like it came from nowhere.
 */
function SelectionContextChip({ count, rows, onClear }) {
  const preview = (rows || [])
    .slice(0, 2)
    .map((r) => r.title || r.name || "scenario")
    .join(", ");
  const rest = count > 2 ? ` +${count - 2}` : "";
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{
        px: 1.5,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "action.hover",
      }}
    >
      <Iconify
        icon="solar:layers-minimalistic-linear"
        width={14}
        sx={{ color: "text.tertiary", flexShrink: 0 }}
      />
      <Typography
        sx={{ typography: "s3", color: "text.secondary", flex: 1, minWidth: 0 }}
        noWrap
      >
        Editing <b>{count}</b> scenario{count === 1 ? "" : "s"} — {preview}
        {rest}
      </Typography>
      <Tooltip arrow title="Clear selection">
        <IconButton size="small" onClick={onClear}>
          <Iconify
            icon="solar:close-circle-linear"
            width={14}
            sx={{ color: "text.tertiary" }}
          />
        </IconButton>
      </Tooltip>
    </Stack>
  );
}
SelectionContextChip.propTypes = {
  count: PropTypes.number,
  rows: PropTypes.array,
  onClear: PropTypes.func,
};

/*
  Guided mode's one question: which kind of scenarios to write. The option
  picked is what the scenarios are written for.
*/
function guidedScenarioQuestion() {
  return {
    step: 1,
    total: 1,
    prompt: "What kind of scenarios should I write?",
    multiSelect: false,
    options: [
      {
        label: "Happy path",
        description: "Standard requests with no edge cases",
      },
      {
        label: "Adversarial",
        description: "Rushed callers, off-topic tangents and skepticism",
      },
      {
        label: "Tool-fault cases",
        description:
          "A tool returns unexpected results and the agent has to cope",
      },
    ],
  };
}

function SystemBanners({ env, envState, patch }) {
  const versions = environmentVersions(env, envState);
  const newest = versions[0];
  const active = versions.find((v) => v.current) || newest;
  const offLatest = active && newest && active.label !== newest.label;

  const buildStatus = env.buildStatus;
  const buildProgress = env.buildProgress;

  if (buildStatus !== "building" && !offLatest) return null;

  return (
    <Stack spacing={0}>
      {buildStatus === "building" && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{
            px: 3,
            py: 1.25,
            bgcolor: "status.discovery.bg",
            borderBottom: "1px solid",
            borderColor: "status.discovery.border",
          }}
        >
          <Box
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: "primary.main",
              animation: "wb-pulse 1.4s ease-in-out infinite",
              "@keyframes wb-pulse": {
                "0%,100%": { opacity: 0.4 },
                "50%": { opacity: 1 },
              },
              flexShrink: 0,
            }}
          />
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 600,
              color: "primary.main",
              flexShrink: 0,
            }}
          >
            Environment is still being built
          </Typography>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {buildProgress?.done != null && buildProgress?.total != null
              ? `${buildProgress.done} of ${buildProgress.total} steps done.`
              : "Scenarios and personas are still deriving."}{" "}
            You can leave and come back — this page will fill in as each stage
            lands.
          </Typography>
        </Stack>
      )}

      {offLatest && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{
            px: 3,
            py: 1.25,
            bgcolor: "background.neutral",
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Iconify
            icon="solar:history-linear"
            width={14}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography
            sx={{
              typography: "s2",
              fontWeight: 600,
              color: "text.primary",
              flexShrink: 0,
            }}
          >
            Editing off {envLabelOf(env, envState, active.label)}
          </Typography>
          <Typography
            sx={{
              typography: "s2",
              color: "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            Latest is <b>{envLabelOf(env, envState, newest.label)}</b>. Runs
            from here will stamp against{" "}
            {envLabelOf(env, envState, active.label)}, and any edits sit on{" "}
            {envLabelOf(env, envState, active.label)}, not on the latest world.
          </Typography>
          <Button
            variant="outlined"
            size="small"
            onClick={() => patch({ activeEnvVersion: newest.label })}
            sx={{ color: "text.primary", flexShrink: 0 }}
          >
            Switch to {envLabelOf(env, envState, newest.label)}
          </Button>
        </Stack>
      )}
    </Stack>
  );
}

SystemBanners.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func.isRequired,
};

/* The builder's first note on a design with nothing to build: what it read
   from the attached files, if anything, then the one thing it needs. */
/* After reading the files: what each gave the design, in one line. */
function designFoundGreeting(env, envState) {
  const f = designSourcesSummary(env, envState);
  const names = f.sources
    .filter((x) => !f.unusable.some((u) => u.name === x.name))
    .map((x) => x.name)
    .join(", ");
  const tables = (env.seed?.tables || []).length + f.tableItems.length;
  const tools = (env.tools || []).length;
  const rules = (env.rules || []).length + f.ruleItems.length;
  const bits = [
    tables && `${tables} kind${tables === 1 ? "" : "s"} of record`,
    tools && `${tools} tool${tools === 1 ? "" : "s"}`,
    rules && `${rules} rule${rules === 1 ? "" : "s"}`,
  ].filter(Boolean);
  const unread = f.unusable.length
    ? ` I couldn't read ${f.unusable.map((x) => x.name).join(", ")}.`
    : "";
  return `I read ${names} — the design has ${bits.join(", ")}, each saying where it came from.${unread} It's on the right; nothing is built until you approve.`;
}

function emptyDesignGreeting(env, envState) {
  const f = designSourcesSummary(env, envState);
  /* Only the files it could read are "read"; the rest are named as such. */
  const readNames = f.sources
    .filter((x) => !f.unusable.some((u) => u.name === x.name))
    .map((x) => x.name);
  /* The same example as the banner on the right. */
  const ask = f.sources.length
    ? "What does the agent do? For example: “it triages new issues: labels, assigns and closes duplicates.”"
    : "What does the agent work with, and what can it do? For example: “customers and their orders; it can look up an order and refund up to $200.”";
  const unread = f.unusable.length
    ? ` I couldn't read ${f.unusable.map((x) => x.name).join(", ")}.`
    : "";
  if (!readNames.length && f.unusable.length)
    return `I couldn't read ${f.unusable.map((x) => x.name).join(", ")}, so there's nothing to design from yet. ${ask}`;
  if (f.ruleItems.length)
    return `I read ${readNames.join(", ")} — it gives ${f.ruleItems.length} rule${f.ruleItems.length === 1 ? "" : "s"}, now in the design.${unread} It doesn't say what the agent works with, so there's nothing to build yet. ${ask}`;
  if (f.sources.length)
    return `I read ${readNames.join(", ")}, but ${readNames.length === 1 ? "it doesn't" : "they don't"} name records or actions for the agent.${unread} ${ask}`;
  return `Your description doesn't name any records or actions yet, so there's nothing to build.${unread} ${ask}`;
}
