// Workspace shell copy. Strings live here rather than inline so the shell, the
// build-page in-place swap and the tests share them. Each part's own copy sits
// next to it; the exports below keep the old import path working.
import { uiOnlyText } from "../uiOnlyText";

export { AGENT_VERSIONS_COPY } from "./agents/agents.constants";
export { BUILD_QUESTION_COPY } from "./buildQuestion.constants";
export {
  BUILD_STOPPED_COPY,
  FAILURE_ATTRIBUTION_COPY,
  HELD_END_COPY,
  STOPPED_NOTE_COPY,
  SUPPORTED_AGENTS_DOCS_HREF,
  TOOL_SHAPES_DOCS_HREF,
} from "./buildStopped.constants";
export { DRAFTS_COPY, REVIEW_COPY } from "./drafts/drafts.constants";
export {
  RUN_DIALOG_COPY,
  agentDiffersHint,
  agentDiffersTag,
  lockedVersionSplitInline,
  lockedVersionSplitLabel,
} from "./run/run.constants";
export { COMPARE_COPY } from "./runs/compare/compareCopy.constants";
export { VERSIONS_COPY } from "./versions/versions.constants";
export {
  GAP_AREA_TO_TAB,
  TAB_SKELETON_COPY,
  TAB_UNAVAILABLE_COPY,
  TAB_WAITING_COPY,
  WORKSPACE_SUB_TAB_LABEL,
  WORKSPACE_TABS,
  WORKSPACE_TAB_GROUPS,
} from "./workspaceTabs.constants";

// Trails a saved scenario count while the unsaved changes hold more.
export const unsavedNote = (n) => (n > 0 ? ` · ${n} unsaved` : "");

// Header, overflow-menu and empty-state copy for the workspace shell.
export const WORKSPACE_COPY = {
  buildLock: {
    building: "Available once the build finishes.",
    stopped: "The build has to finish first. The strip at the top says how.",
  },
  back: "All environments",
  designSaved:
    "Saved as v1. Nothing runs until you connect an agent and start a run.",
  designChatFrozen: uiOnlyText(
    "UI only: replying to the builder isn't wired yet",
    "Replying to the builder isn't available yet",
  ),
  live: "Ready",
  awaitingApprovalLabel: "Awaiting approval",
  awaitingApprovalTooltip:
    "The design is waiting for your approval. Nothing is built until you approve it.",
  needsInputLabel: "Needs input",
  needsInputTooltip:
    "The build paused because required credentials or inputs are missing. Provide them to resume from the paused step.",
  needsReviewLabel: "Needs review",
  needsReviewTooltip:
    "Finish the choices under Sources before approving the design.",
  needsChangesLabel: "Can't approve",
  needsChangesTooltip:
    "This design can't be approved as it is. Discard it and create the environment again.",
  parkedLabel: "Paused",
  parkedTooltip: "This review paused while waiting. Select Continue to resume.",
  readingLabel: "Reading the agent",
  readingTooltip:
    "Reading the agent to plan its environment. Nothing is built yet.",
  readingSourcesLabel: "Reading sources",
  readingSourcesTooltip:
    "Reading the uploaded sources before you can approve the design. Nothing is built yet.",
  applyingSourcesLabel: "Applying changes",
  applyingSourcesTooltip:
    "Applying your changes to the sources. Wait for this to finish before approving.",
  addingSourcesLabel: "Adding sources",
  addingSourcesTooltip:
    "Adding the approved sources before starting the build.",
  sourceFailedLabel: "Source failed",
  sourceFailedTooltip:
    "A source couldn't be read. Try again or remove it to continue.",
  buildingLabel: "Building",
  finalizingLabel: "Finalizing",
  failedLabel: "Build stopped",
  liveTooltip:
    "Environment is ready to run. You can edit via the builder or inline.",
  buildingTooltip: "Environment is still being built…",
  designingTooltip:
    "The builder is drafting the design. You approve it before anything is built.",
  finalizingTooltip: "Wrapping up the build…",
  cancellingLabel: "Cancelling",
  cancellingTooltip: "Stopping the build and cleaning up its sandbox.",
  cancelledLabel: "Build stopped",
  cancelledTooltip: "You stopped this build before it finished.",
  expiredLabel: "Expired",
  expiredTooltip:
    "Source review expired. Prepare a new review to use these sources.",
  runningTooltip:
    "A simulation is running. Results land under Runs when it finishes.",
  failedTooltip:
    "The build stopped before it finished. Try again to finish it before running.",
  designTooltip:
    "A designed environment has no agent of its own. Connect your agent on the Overview to run it.",
  run: "Run simulation",
  // Run simulation ▾ (the design): run it here, or open Run from code.
  runHere: "Run here",
  runHereHint: "Starts now. You watch it here, and it lands in Runs.",
  runFromCode: "Run from code",
  runFromCodeHint:
    "The same run from Python or Node, with this environment and its repeats, and a run's failures for your coding agent.",
  runFromCodeUnsaved:
    "Available once the environment is saved in your workspace.",
  schedule: "Schedule",
  scheduleHint:
    "Runs a named suite every day or week and emails you on a drop.",
  scheduleUnsaved: "Save the environment to schedule its runs.",
  moreActions: "More actions",
  fork: "Fork environment",
  forkHint:
    "Duplicate the world for a different agent or team. Agent + runs reset.",
  deleteEnv: "Delete environment",
  deleteEnvHint:
    "Remove this environment and cancel any live run. This can't be undone.",
  notFound: {
    title: "Environment not found",
    body: "It may have been removed from your workspace.",
    action: "Back to environments",
  },
  // Shown when the environment can't be loaded for a reason other than a clean
  // 404 (a server error, a network failure) — recoverable, so it offers a retry.
  loadError: {
    title: "Couldn’t load this environment",
    body: "Something went wrong fetching it. Retry, or go back to your environments.",
    retry: "Retry",
  },
  // The environment's status loaded but its details (contract, world, agent,
  // counts) did not. Every tab reads those, so none is shown half-filled.
  detailError: {
    title: "Couldn’t load this environment’s details",
    body: "Its contract, world and counts didn’t load, so the tabs would show the wrong thing. Retry to load them again.",
    retry: "Retry",
  },
  // The route-level error boundary fallback: a render error was caught instead of
  // blanking the page.
  crashed: {
    title: "This environment couldn’t be displayed",
    body: "Something went wrong rendering this page. Reload to try again, or go back to your environments.",
    reload: "Reload",
  },
  viewer: {
    run: "You don't have permission to start runs.",
    export: "You don't have permission to export run results.",
    stop: "You don't have permission to stop runs.",
    edit: "You don't have permission to edit this environment.",
    rename: "You don't have permission to rename environments.",
    delete: "You don't have permission to delete environments.",
    create: "You don't have permission to create environments.",
    cancel: "You don't have permission to cancel builds.",
    retry: "You don't have permission to start builds.",
    approve: "You don't have permission to approve designs.",
    chat: "You don't have permission to send messages to the builder.",
    secrets: "You don't have permission to change secrets.",
    agentVersion: "You don't have permission to create agent versions.",
    versions: "You don't have permission to change versions.",
    rebuild: "You don't have permission to answer rebuild prompts.",
    drafts: "You don't have permission to save or discard drafts.",
    scenarios: "You don't have permission to change scenarios.",
    actors: "You don't have permission to change actors.",
    evals: "You don't have permission to change evaluations.",
    runEvals: "You don't have permission to run evaluations.",
  },
  runBlocked: {
    agent: "No agent is connected to this environment yet",
    scenarios: "Add scenarios on the Scenarios tab",
    generic: "Setup incomplete",
    starting: "Starting a run",
    notReady: "This environment hasn't finished building",
    noRunTest:
      "This environment isn't linked to a run yet. Rebuild it to run simulations.",
    detailFailed: "This environment's details didn't load. Retry them first.",
    detailLoading: "Loading this environment's details",
    design: uiOnlyText(
      "UI only: runs start once this environment and its agent are on the server",
      "Runs start once this environment and its agent are on the server",
    ),
  },
  // The env-version pin: lists every version of the world, and makes
  // another one the default.
  pin: {
    prefix: "env",
    heading: "Environment versions",
    subtitle: "Runs use the default version. You can roll back to another one.",
    default: "default",
    rollBack: (label) => `Roll back to ${label}`,
    fullHistory: "See full history",
    draftNote:
      "Your unsaved edits. It gets a number once you review and save it.",
  },
  // Banner shown while the derivation is still in flight — the panels below are
  // loading and this explains why.
  // The strip under the header: the environment / agent version pairing when
  // versioning is on, else the agent version under test; stated, not selected.
  versionBar: {
    // A design's environment, before it's on the server.
    design: {
      noAgent: "No agent yet",
      agent: "Agent",
      environment: "environment",
      notRun: "not run yet",
      scenarios: (n) => `${n} scenario${n === 1 ? "" : "s"}`,
    },
    envPrefix: "environment",
    agentPrefix: "Agent",
    suitePrefix: "scenarios",
    // Labels the agent under test when versioning is off.
    testSubject: "Test subject",
    noSubject: "None yet",
    untilAgent: "Versions start once you connect an agent.",
    // The agent has no name on record; the Overview agent card says the same.
    unnamedAgent: "Agent",
    beforeVersioning: "before versioning",
    beingBuilt: "being built",
    noAgent: "none",
    scenariosShared: (n, unsaved = 0) =>
      `${n} scenario${n === 1 ? "" : "s"}${unsavedNote(unsaved)}`,
    // Either label can be missing: an environment with agent versions but no
    // environment version yet, or one with no default agent version.
    pairingTooltip: (envLabel, envNote, agentLabel) =>
      [
        envLabel
          ? `Runs replay environment ${envLabel}${envNote ? ` (${envNote})` : ""}.`
          : "This environment has no environment version yet.",
        agentLabel
          ? `The environment's default agent version is ${agentLabel}; other agent versions can run against the same environment.`
          : "No default agent version is set for this environment.",
      ].join(" "),
    historyHint: "Click a version for its history and to roll back.",
    noVersionsTooltip:
      "This environment has no versions yet. One is recorded the next time it is built or saved.",
    subjectTooltip:
      "The agent version runs are scored against. Other agents can run against this environment too, and the environment stays the same.",
    scenariosTooltip:
      "Scenarios belong to the environment, so the same set runs against any agent version",
    defaultSuiteTooltip: (label) =>
      `The number of scenarios in the default scenario version, ${label}. The same set runs against any agent version.`,
  },
};

// The banner under the version bar while a new default agent is checked with this environment, and how it ended.
export const AGENT_MOVE_COPY = {
  checking: (next) => `Checking ${next} with this environment`,
  stays: (current) => `${current} stays the default while it's checked.`,
  slow: "This is taking longer than usual.",
  open: "Open agent versions",
  nowDefault: (next) => `${next} is now the default agent`,
  ended: (next, why) => `${next}: ${why}`,
  dismiss: "Dismiss",
};

export const REPLACED_ENV_COPY = {
  title: "Delete the stopped environment?",
  body: "stopped, and this build replaces it. Deleting it removes it and everything derived from it (scenarios, personas, evals, and run history). This cannot be undone.",
  keep: "Keep it",
  confirm: "Delete",
};
