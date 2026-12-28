// Workspace shell copy and tab metadata, ported from the designer's
// EnvironmentWorkspace.jsx and DerivedPanels.jsx. Strings live here rather than
// inline so the shell, the build-page in-place swap and the tests share them.
import { uiOnlyText } from "../uiOnlyText";

// The workspace views. Each has its own id, so a deep link (?tab=contract)
// opens it. The rail shows WORKSPACE_TAB_GROUPS below, and a group with more
// than one view lists them in a second row. Overview is the default landing
// view. Scenarios, Evaluations,
// Runs and Epochs badge the length of their matching env-state slice. The
// Overview id is "overview" (URL reads ?tab=overview), and its panel
// component/folder keep the OverviewPanel name.
export const WORKSPACE_TABS = [
  { id: "overview", label: "Overview", icon: "solar:widget-5-linear" },
  { id: "world", label: "World & tools", icon: "solar:global-linear" },
  { id: "contract", label: "Contract", icon: "solar:document-text-linear" },
  { id: "actors", label: "Actors", icon: "solar:users-group-rounded-linear" },
  { id: "composition", label: "Alignment", icon: "solar:routing-2-linear" },
  {
    id: "scenarios",
    label: "Scenarios",
    icon: "solar:layers-minimalistic-linear",
    badge: "scenarios",
  },
  {
    id: "evals",
    label: "Evaluations",
    icon: "solar:shield-check-linear",
    badge: "evals",
  },
  {
    id: "runs",
    label: "Runs",
    icon: "solar:play-circle-linear",
    badge: "runs",
  },
  // Shown only once the environment has a fix (Fix my agent).
  {
    id: "improvements",
    label: "Epochs",
    icon: "solar:magic-stick-3-linear",
    badge: "improvements",
  },
  // Shown only once RL training is in use here: rl-access says locked or has sessions.
  {
    id: "rl-training",
    label: "RL training",
    icon: "solar:cpu-bolt-linear",
    badge: "rlRuns",
  },
  // Shown only when the environment has versioning switched on.
  { id: "versions", label: "History", icon: "solar:history-linear" },
  {
    id: "settings",
    label: "Settings",
    icon: "solar:settings-linear",
  },
];

// The rail, kept short as features land. World holds what defines the
// environment; Runs holds everything that ran against it. History stays a tab of
// its own: it covers environment, agent and scenario versions, so it can't live
// under the environment's version pin. Settings is a gear at the end of the
// rail, not a group. A group shows while any of its views can, and opens on its
// first visible view.
export const WORKSPACE_TAB_GROUPS = [
  { id: "overview", label: "Overview", children: ["overview"] },
  {
    id: "setup",
    label: "World",
    children: ["world", "contract", "actors", "composition"],
  },
  {
    id: "scenarios",
    label: "Scenarios",
    children: ["scenarios"],
    badge: "scenarios",
  },
  { id: "evals", label: "Evaluations", children: ["evals"], badge: "evals" },
  {
    id: "runs",
    label: "Runs",
    children: ["runs", "improvements", "rl-training"],
    badge: "runs",
  },
  // Shown only when the environment has versioning switched on.
  { id: "versions", label: "History", children: ["versions"] },
];

// Inside a group a view can read differently than its own name, so the second
// row never repeats the group's: World → Tools & data, Runs → Simulations.
export const WORKSPACE_SUB_TAB_LABEL = {
  world: "Tools & data",
  runs: "Simulations",
  "rl-training": "Training runs",
};

export const GAP_AREA_TO_TAB = {
  Contract: "contract",
  Grading: "evals",
  Tools: "world",
};

// Header, overflow-menu and empty-state copy for the workspace shell.
// Trails a saved scenario count while the unsaved changes hold more.
export const unsavedNote = (n) => (n > 0 ? ` · ${n} unsaved` : "");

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

// The History tab: the agent, environment and scenario versions of this
// environment, what changed in each, and which scenarios a suite version holds.
export const VERSIONS_COPY = {
  savedWithoutCheck: "Saved without a check",
  pieces: {
    agent: "Agent",
    environment: "Environment",
    suite: "Scenarios",
  },
  empty: {
    title: "This environment has no versions yet",
    body: "A version is recorded the next time the environment is built or saved.",
  },
  loading: "Loading versions",
  loadError: "Couldn't load the versions. Try again in a moment.",
  disabled: "Versioning is switched off for this environment.",
  default: "default",
  unlabelled: "Unnumbered version",
  status: { draft: "draft", discarded: "discarded" },
  origin: {
    authoring: "Built",
    extend: "Extended",
    chat: "Saved from chat",
    manual: "Edited",
    backfill: "Recorded from before versioning",
    nudge: "Rebuilt",
    creation: "Created",
    push: "Pushed",
    upload: "Uploaded",
    prompt: "Prompt changed",
    agent_payload: "Settings changed",
    credentials: "Credentials changed",
    provider_sync: "Synced from provider",
    fix: "Epoch",
    release: "From a prebuilt release",
  },
  by: (name) => `by ${name}`,
  // Making a version the default; the move itself rebuilds nothing.
  makeDefault: {
    action: "Make default",
    actionFor: (label) => `Make ${label} the default`,
    title: (label, piece) => `Make ${label} the default ${piece}?`,
    pieces: {
      agent: "agent version",
      environment: "environment",
      suite: "scenario version",
    },
    body: "New runs use it. If this combination hasn't run before, the next run prepares it first.",
    // The server checks a new agent with the environment first, unless the pair is already certified or can't be checked.
    agentBody:
      "If it hasn't been checked with this environment yet, it's checked first. Until the check ends, runs keep using the current default.",
    confirm: "Make default",
    pending: "Making default…",
    // The design's wording for moving an environment or scenario version's
    // default; it moves the default the same way.
    rollBack: {
      action: (piece, label) => `Roll back to ${piece} ${label}`,
      title: (piece, label) => `Roll back to ${piece} ${label}?`,
      confirm: "Roll back",
      pending: "Rolling back…",
      pieces: { environment: "environment", suite: "scenarios" },
    },
    error: "Couldn't change the default. Try again in a moment.",
  },
  detail: {
    // The row above names the version, so the heading doesn't again.
    changes: "What changed",
    compareWith: "Compared with",
    previous: "Its previous version",
    // The version it was made from, named so it isn't listed twice.
    previousNamed: (label) => `Its previous version (${label})`,
    unsavedDraft: "Unsaved draft",
    first:
      "This is the first version, so there is nothing earlier to compare with.",
    noChange: "Nothing changed.",
    noRecord: "No change record for this version.",
    notComparable: "These two versions can't be compared.",
    loading: "Loading the changes",
    membersLoading: "Loading the scenarios in this version",
    loadError: "Couldn't load the changes.",
    // The whole version, which the comparison above doesn't change.
    scenarios: (label, n) =>
      n === 1 ? `The 1 scenario in ${label}` : `All ${n} scenarios in ${label}`,
    membersError: "Couldn't load the scenarios in this version.",
  },
  diff: {
    tools: "Tools",
    rules: "Rules",
    useCases: "Use cases",
    fields: "Contract fields changed",
    modality: "Modality",
    subGoals: "Sub-goals",
    actors: "Actors",
    actorsUnknown:
      "Actors of one of these versions aren't known, so actor changes aren't shown.",
    files: "World files",
    filesUnknown:
      "World files of the earlier version aren't known, so file changes aren't shown.",
    added: "Added",
    removed: "Removed",
    changed: "Changed",
    scenariosAdded: "Scenarios added",
    scenariosRemoved: "Scenarios removed",
    scenariosChanged: "Scenarios changed",
    // A scenario's fields as the server names them, in the scenario
    // editor's words.
    scenarioFields: {
      name: "Name",
      instruction: "What the caller wants",
      use_case: "Use case",
      branch: "Branch",
      tests: "Passes when",
      folder: "Folder",
      persona: "Persona",
      coverage: "Coverage",
      sub_goals: "Sub-goals",
      keywords: "Keywords",
      background_noise: "Background noise",
      max_turns: "Max turns",
      actors: "Actors",
      pre_run: "Pre-run steps",
      history: "History",
      starts_with: "Starts with",
      faults: "Faults",
      limits: "Limits",
    },
    // Scenarios that changed the same fields, under one line.
    changedGroup: (words, n) =>
      `${words.join(", ")} · ${n} scenario${n === 1 ? "" : "s"}`,
    source: "Source changed",
    prompt: "Prompt changed",
    variables: "Variables",
  },
  members: {
    key: "Key",
    name: "Name",
    useCase: "Use case",
  },
  // Each History row's actions menu.
  menu: {
    label: "Version actions",
    seeChanges: "See what changed",
    hideChanges: "Hide what changed",
  },
  // The History tab: every version as one timeline, newest first.
  history: {
    title: "Timeline",
    subtitle:
      "Scenario edits make a scenario version; any other change makes an environment version. Nothing is deleted.",
    filterLabel: "Show versions of",
    filters: {
      environment: "Environment",
      suite: "Scenarios",
      agent: "Agent",
    },
    emptyKind: {
      environment: "No environment versions yet.",
      suite: "No scenario versions yet.",
      agent: "No agent versions yet.",
    },
    none: "None yet",
    tiles: {
      environment: "Environment",
      inUse: "latest · runs use this",
      newer: "runs use this · a newer one exists",
      agent: "Agent being tested",
      agentSub: "default agent version",
      scenarios: "Scenarios",
      scenariosSub: (n) => `${n} scenario${n === 1 ? "" : "s"} in this version`,
      evaluations: "Evaluations",
      evaluationsSub: "score each run",
    },
    days: { today: "Today", yesterday: "Yesterday", earlier: "Earlier" },
    badges: {
      inUse: "runs use this",
      tested: "being tested",
      latest: "latest",
      draft: "draft",
      validating: "validating",
    },
    unsaved: "unsaved changes",
  },
};

// The environment's agent versions and their credentials (Overview → Manage
// versions). Credential values are never shown; only their names are.
export const AGENT_VERSIONS_COPY = {
  title: "Agent versions",
  empty: "This environment's agent has no versions yet.",
  loadError: "Couldn't load the agent versions. Try again in a moment.",
  disabled: "Versioning is switched off for this environment.",
  preflight: {
    pending: "Checking…",
    failed: "Check failed",
    passed: "Check passed",
  },
  checks: {
    passed: "passed",
    failed: "failed",
    skipped: "skipped",
  },
  missing: (names) => `Missing: ${names.join(", ")}`,
  invalid: (names) => `Rejected by the provider: ${names.join(", ")}`,
  unverified: (names) =>
    `Couldn't verify ${names.join(", ")}: the provider answers the same whether or not the key is valid. Check the key and the base URL.`,
  checkError: (code) => `The check couldn't finish (${code}).`,
  // Why a version whose check passed is not this environment's default.
  activation: {
    environment_busy: "Not made default: the environment was busy",
    rollback_unavailable:
      "Not made default: this combination hasn't been prepared yet",
    not_parent_default:
      "Not made default: the default changed while it was checked",
    default_moved_by_hand:
      "Not made default: the default was changed by hand while it was checked",
    superseded: "Not made default: a later change is already the default",
    discarded: "Not made default: it was discarded while it was checked",
    environment_gone: "Not made default: the environment was deleted",
    not_requested:
      "Not made default: its credentials were changed for another environment",
    offered: "Offered to this environment: rebuild from its card to use it",
    pinned: "Not made default: this environment is pinned to its version",
    unmeasured: "Offered: the change couldn't be judged yet, so nothing moved",
    major_change:
      "Offered: tools or rules changed, so this environment was not moved",
    not_bound: "Not made default: this environment can't use this version",
    rerun_only: "Made for a single rerun; not used as the default",
    failed: "Not made default: something went wrong; make it default by hand",
    validating:
      "Becomes the default once it passes a check with this environment",
    pair_failed: "Not made default: it failed its check with this environment",
    validation_retry:
      "Not made default: its check with this environment couldn't finish; make it default to try again",
  },
  activationOther: (code) => `Not made default (${code})`,
  // Read aloud when a version's check starts or lands.
  checkStatus: (label, status) => `${label}: ${status}`,
  discard: {
    action: "Discard",
    actionFor: (label) => `Discard ${label}`,
    title: (label) => `Discard ${label}?`,
    body: "It stays in this list but can no longer be run or made the default.",
    confirm: "Discard",
    pending: "Discarding…",
    error: "Couldn't discard this version. Try again in a moment.",
  },
  retry: {
    action: "Check again",
    actionFor: (label) => `Check ${label} again`,
    pending: "Starting…",
    error: "Couldn't start the check again. Try again in a moment.",
  },
  credentials: {
    title: "Credentials",
    subtitle: (label) => `Variables the default version ${label} runs with.`,
    none: "No credentials are stored for the default version.",
    noDefault: "There's no default agent version yet.",
    requiredMissing: "required, not set",
    change: "Change values",
    checkRunning: "A credentials check is still running",
    newNameHint:
      "Adding variables may not be possible yet: this environment may have to be prepared again with them.",
    formHint:
      "Only the values you fill in change; every other variable keeps its value. Saving makes a new agent version, which is checked before it becomes the default.",
    name: "Name",
    value: "Value",
    addVariable: "Add variable",
    // Drops the row from this change only; the stored value stays.
    removeVariable: (name) => `Don't change ${name || "this variable"}`,
    invalidName:
      "Use letters, digits and underscores, not starting with a digit.",
    duplicateName: "This name is used twice.",
    fileLabel: "Google service-account JSON",
    chooseFile: "Upload JSON file",
    removeFile: "Remove file",
    uploading: "Uploading…",
    uploadError: "Couldn't upload the file.",
    nothingToSave: "Fill in at least one value or upload a file.",
    cancel: "Cancel",
    save: "Save values",
    saving: "Saving…",
    saved: (label) => `Saved as ${label}.`,
    errors: {
      credential_blob_too_large:
        "These values are too large to store. Remove some and try again.",
      agent_versions_unavailable:
        "This environment's agent can't take new credentials yet.",
      credential_file_invalid: "The credential file isn't valid.",
      secret_not_found: "The uploaded file has expired. Upload it again.",
      credential_missing: (error) =>
        `A stored value for ${error?.name || "a variable"} is missing; enter it again.`,
      version_not_runnable:
        "These variables can't be used yet: this environment would have to be prepared again with them, and that's turned off.",
    },
    error: "Couldn't save the values. Try again in a moment.",
  },
  // A new upload, prompt or settings for the agent, made in the environment.
  change: {
    watching: (repository, ref) =>
      `Watching ${repository} @ ${ref || "the default branch"}`,
    builtFrom: (repository, ref) =>
      `Built from ${repository} @ ${ref || "the default branch"}`,
    watchHint:
      "New commits become new agent versions automatically; they're checked before becoming the default.",
    checkRunning: "Another change is still being checked",
    upload: "Upload new source",
    uploading: (progress) => `Uploading… ${progress}%`,
    creating: "Saving…",
    editPrompt: "Edit prompt",
    prompt: "Prompt",
    evalInstructions: "Instructions used for evaluation",
    evalInstructionsHint: (provider) =>
      `Your ${provider || "provider"} assistant keeps its own prompt; this only changes how runs are judged.`,
    count: (length, max) =>
      `${length.toLocaleString()} / ${max.toLocaleString()}`,
    phoneNumber: "Phone number",
    phoneHint: "In international format, like +14155550100.",
    savePrompt: "Save",
    cancel: "Cancel",
    created: (label) =>
      label
        ? `New version ${label} is being checked.`
        : "The new version is being checked.",
    errors: {
      version_not_runnable:
        "A changed agent can't run yet: preparing new combinations is turned off.",
      agent_unchanged: "Nothing changed.",
      agent_connected:
        "This agent is managed on the Agents page; change it there.",
      agent_change_unsupported: "This agent's source doesn't take that change.",
      archive_source_not_found: "The upload expired; upload the folder again.",
    },
    error: "Couldn't save the change. Try again in a moment.",
  },
  // The environment nudge for a version, the same one the chat card shows.
  nudge: {
    title: "This environment can be rebuilt with this version",
    files: (n) => `${n} file${n === 1 ? "" : "s"} changed`,
    variables: (n) => `${n} variable${n === 1 ? "" : "s"} changed`,
    prompt: "prompt changed",
    settings: "settings changed",
    skipped: "Update skipped",
  },
};

export const RUN_DIALOG_COPY = {
  trialsLockedByBenchmark: "Locked by benchmark release",
  seed: "Seed (optional)",
  seedNew: "New seed",
  edit: "Edit",
  done: "Done",
  default: "default",
  none: "None yet",
  loading: "Loading versions…",
  loadError: "Couldn't load the versions. Try again before starting the run.",
  disabled: "Versioning is switched off, so the run uses the current versions.",
  checking: "Checking these versions and what the run would block…",
  planError:
    "Couldn't check these versions and what the run would block. The run can still start; a blocked one is refused.",
  retryPlan: "Try again",
  refused: "These versions can't run.",
  // Refusals whose words are ours, by code; any other shows the server's.
  errors: {
    pair_validating:
      "These versions are being checked together. Run them once the check ends.",
    pair_failed:
      "These versions failed their check together. Fix them and check again.",
    run_limit_over_policy:
      "Run limit exceeds the workspace maximum credits per run.",
    run_limit_unpriced:
      "No price is set for this simulation, so a credit limit cannot be enforced.",
    run_limit_unavailable:
      "Run credit limits are only available with cloud billing.",
  },
  acceptVersions: "Use these versions",
  rerunFallback:
    "That run's versions can't run now. Use the current defaults instead?",
  rerunAgentFallback:
    "That run's agent version can't run now. Use the current default agent instead?",
  allScenarios: (n, suite) =>
    n === 1
      ? `Runs the 1 scenario in ${suite}.`
      : `Runs all ${n} scenarios in ${suite}.`,
  allCurrentScenarios: (suite) => `Runs all scenarios in ${suite}.`,
  emptySuite: (suite) => `${suite} has no scenarios to run.`,
  selectedScenarios: (n) => `Runs ${n} selected scenario${n === 1 ? "" : "s"}.`,
  membersError: "Couldn't load the scenarios in this version.",
  // Starts the pick again from every scenario of the picked version.
  pickAll: "Select all scenarios",
  tooManyLeftOut: (n) =>
    `Over ${n} left out. Clear the list and tick the ones to run instead.`,
  trials: (n) => `${n} repeat${n === 1 ? "" : "s"} each.`,
  // The train or test split of the picked versions' lock.
  split: {
    label: "Split",
    all: "All scenarios",
    option: (split, n) =>
      `${split === "train" ? "Train" : "Test"} split · ${n} scenario${n === 1 ? "" : "s"}`,
    line: (split, n, lockedVersion) =>
      `Runs the ${split} split of lock ${lockedVersion}: ${n} scenario${n === 1 ? "" : "s"}.`,
    empty: (split) => `The ${split} split has no scenarios to run.`,
    loadError: (split) => `Couldn't load the scenarios in the ${split} split.`,
    // Under the locked list: why it can't change, and the user's own picks it sets aside.
    locked: (split, picks) =>
      picks
        ? `Only the ${split} split's scenarios run, so this list is locked and your ${picks} picked scenario${picks === 1 ? " isn't" : "s aren't"} used. Pick All scenarios to choose them again.`
        : `Only the ${split} split's scenarios run, so this list is locked. Pick All scenarios to choose your own.`,
    rerunFallback:
      "That run's versions are unlocked now, so this run doesn't use its split.",
  },
  heldBack: (n, tools) =>
    n
      ? `${n} scenario${n === 1 ? "" : "s"} held back: ${tools.join(", ")} ${tools.length === 1 ? "reaches" : "reach"} production`
      : `${tools.join(", ")} ${tools.length === 1 ? "reaches" : "reach"} production, so this test blocks ${tools.length === 1 ? "its" : "their"} calls`,
  details: "Details",
  hideDetails: "Hide details",
  blockedTool: (tool) =>
    `Blocked: ${tool} reaches production, so this test blocks its calls. Serve it from the agent's tools service or remove it.`,
  usedBy: (names) => `Scenarios that use it: ${names.join(", ")}.`,
  allBlocked: (tools) =>
    `Every selected scenario needs ${tools.join(", ")}, which this test blocks. Serve it from the agent's tools service or remove it, then run again.`,
  cancel: "Cancel",
  run: "Run",
  runAnyway: "Run anyway",
  // How many scenarios the run sends; held ones are never sent.
  runCount: (n) => `Run ${n} ${n === 1 ? "scenario" : "scenarios"}`,
  heldBackLabel: "Held back",
  heldBackNote: "never sent, recorded as not run",
  heldScenarios: (n) => `${n} ${n === 1 ? "scenario" : "scenarios"}`,
  howToFix: "How to fix",
  heldGrid: { scenarios: "Scenarios", saw: "What we saw", fix: "Fix" },
  heldUnlisted: (n) => `and ${n} more`,
  showAllNames: (n) => `Show all ${n}`,
  showFewer: "Show fewer",
  heldFallback: "Held back",
  // Held-back rows in our words: what the report words per scenario, or not at all.
  heldCodes: {
    pair_failed: "These versions failed their check together",
    not_validated: "Not validated on these versions",
    not_active: "Validated, not saved yet",
    proof_failed: "Its proof failed",
    tool_not_on_agent: "Needs a tool this agent version doesn't have",
    scenario_archived: "Archived",
    unreadable: "Its seed records couldn't be read",
  },
  showWhich: "Show which",
  hideWhich: "Hide",
  changedTitle: "Changed since proved",
  changedHint: "Validate them before relying on the results.",
  allHeld: "Every picked scenario is held back, so nothing would run.",
  starting: "Starting…",
};

// Unsaved changes (drafts) to the environment and its scenarios, made live
// together by one Save. Counts and names only.
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
export const DRAFTS_COPY = {
  title: "Unsaved changes",
  pieces: { environment: "environment", suite: "scenarios" },
  environmentChanges: (n) => plural(n, "change"),
  suiteChanges: ({ added = 0, removed = 0, changed = 0 } = {}) =>
    `${added} added, ${removed} removed, ${changed} changed`,
  lastEdited: (name, when) =>
    name ? `last edited by ${name}, ${when}` : `last edited ${when}`,
  discard: "Discard",
  discarding: "Discarding…",
  discardTitle: "Discard unsaved changes?",
  discardBody:
    "The unsaved changes are removed. The saved versions stay as they are.",
  stale: (piece, from, now) =>
    `These unsaved changes started from ${piece} ${from || "an earlier version"}; it is now ${now || "a newer version"}. Discard them, or ask chat to make them again on the current version.`,
  busy: "Chat is working; save when it finishes",
  refreshingGeneratedScenarios: "Refreshing the generated scenarios…",
  saveError: "Couldn't save the changes. Try again in a moment.",
  decideError: "Couldn't record your decisions. Try again.",
  decideNetworkError:
    "Couldn't reach the server, so your decisions may not have been recorded. Try again.",
  validateError: "Couldn't start validating. Try again in a moment.",
  validation: {
    validating: "Validating the changes. Save opens when it's done.",
    retry: "Validation did not start. Try again",
    superseded: "The environment changed while validating. Validate again",
    // The scenarios to change, else why the pair itself failed.
    failed: (n, reason) => {
      if (n > 0)
        return `Validation failed. ${plural(n, "scenario")} need${n === 1 ? "s" : ""} a change`;
      return reason
        ? `Validation failed: ${reason}`
        : "Validation failed. Validate again";
    },
    check_unavailable:
      "The check is unavailable on our side, so this saves without a check. Re-check the pairing once it is back.",
    unavailable: "Validation isn't available right now. Try again later",
    outdated: "The changes moved since they were validated. Validate again",
  },
  discardError: "Couldn't discard the changes. Try again in a moment.",
  errors: {
    draft_changed:
      "Someone changed these edits a moment ago; review them and save again",
    draft_busy:
      "These changes are being edited right now. Try again in a moment.",
    review_stale:
      "The changes moved since you reviewed them. Review them again.",
    chat_working:
      "Chat is still saving its last changes; try again in a moment",
    rebuild_running: "An update is running; try again when it finishes",
    fix_waiting:
      "The builder is waiting on your answer in the chat. Answer it, then save.",
    environment_busy:
      "The environment is being built or updated; try again when it finishes",
    draft_not_found: "These changes were already saved or discarded.",
    source_generation_in_progress:
      "Save becomes available when source scenario generation finishes.",
    source_generation_not_ready:
      "Prepare the sources again or discard the draft before saving.",
    idempotency_key_reused:
      "These changes moved while saving; press Save again.",
    validation_required: "Validate these reviewed changes, then save them.",
    validation_running:
      "Scenarios are being validated. Save again when it finishes.",
    scenario_index_mismatch:
      "A scenario's entry in the suite list doesn't match the scenario itself. Ask chat to fix that scenario, then save again.",
    change_depends_on_rejected:
      "An accepted change needs one that was rejected. Accept both or reject both, then save again.",
  },
  // The Scenarios tab and the run dialog.
  unsaved: "Unsaved",
  saveToRun: "Save to run",
  saveToRunSelected: "Save the unsaved changes to run these scenarios",
  addedToDraft: "Added to unsaved changes",
  notInRun:
    "Unsaved changes aren't part of this run. Save them first to include them.",
};

// "Run 2", "Runs 2 and 3", "Runs 2, 3 and 5", or named check runs.
const runsNamed = (items) => {
  if (items.every((one) => typeof one === "number")) {
    return items.length > 1
      ? `Runs ${items.slice(0, -1).join(", ")} and ${items.at(-1)}`
      : `Run ${items[0]}`;
  }
  const names = items.map((one) =>
    typeof one === "number" ? `Run ${one}` : one,
  );
  return names.length > 1
    ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`
    : names[0];
};
const lowerFirst = (text) =>
  text ? `${text[0].toLowerCase()}${text.slice(1)}` : "";
const runRef = (target) =>
  typeof target === "number" ? `Run ${target}` : target;

// Comparing 2 to 8 finished runs of the same environment, picked on the Runs
// tab, scenario by scenario. The first run picked is the baseline.
export const COMPARE_COPY = {
  heading: "Compare runs",
  pick: "Select 2 to 8 finished runs to compare",
  picked: (count) =>
    count < 8
      ? `${count} of 8 selected`
      : "8 of 8 selected. Clear one to pick another",
  selectRun: (label) => `Select ${label}`,
  onlyFinished: "Only finished runs can be compared",
  atCap: "8 runs already selected",
  compare: "Compare",
  clear: "Clear",
  back: "Back to runs",
  baseline: "baseline",
  runLabel: (agent, environment) =>
    [agent && `agent ${agent}`, environment && `environment ${environment}`]
      .filter(Boolean)
      .join(" × ") || "before versioning",
  run: (ordinal) => `Run ${ordinal}`,
  checkRun: (label) => `Check run ${label}`,
  removeRun: (name) =>
    `Remove ${typeof name === "number" ? `run ${name}` : lowerFirst(name)}`,
  removeFromComparison: "Remove from this comparison",
  makeBaseline: "Make baseline",
  makeRunBaseline: (name) =>
    `Make ${typeof name === "number" ? `run ${name}` : lowerFirst(name)} the baseline`,
  addRun: "Add run",
  noMoreRuns: "No other finished runs",
  loading: "Comparing runs…",
  error: "Couldn't compare these runs",
  errorBody: "Go back to the runs and pick other finished runs.",
  // The comparison on screen is from before a run was taken up again.
  waitingForRun: (ordinal) =>
    `${ordinal ? `Run ${ordinal}` : "One of these runs"} is being graded again. These are its earlier results; they update when it finishes.`,
  refused: (ordinal) =>
    ordinal ? `Run ${ordinal} can't be compared` : "A run can't be compared",
  removeRefused: (ordinal) =>
    ordinal ? `Remove run ${ordinal}` : "Remove that run",
  tooFew: "Pick at least 2 finished runs to compare",
  empty: "No scenarios match",
  chartTitle: "Score distribution",
  chartEval: "Evaluation",
  noScores: "No evaluation scores in these runs",
  tableTitle: "Scenario by scenario",
  showDiff: "Show diff",
  showDiffHint:
    "Arrows show each call's change against the baseline run's call for the same trial.",
  notRun: "Not run",
  // A run that ran the scenario, but fewer trials than the line shows.
  ranTrials: (n) => `Ran ${n} ${n === 1 ? "trial" : "trials"}`,
  trialCount: (n) => `${n} ${n === 1 ? "trial" : "trials"}`,
  trialsEach: (n) => `${n} ${n === 1 ? "trial" : "trials"} each`,
  envVersion: (label) => `env ${label}`,
  scenarios: (n) => `${n} ${n === 1 ? "scenario" : "scenarios"}`,
  notInEveryRun: (n) => `${n} not in every run`,
  changedVs: (n, target) => `${n} changed vs ${runRef(target)}`,
  numbersFor: "Numbers for",
  baselineTag: "Baseline",
  mustPassRegressed: (n) => `${n} must-pass ${n === 1 ? "test" : "tests"}`,
  // Only "not failed on the baseline" is known: it may not have run there.
  mustPassRegressedTail: (n) =>
    ` ${n === 1 ? "fails" : "fail"} now and didn't fail on the baseline`,
  mustPassFailsIn: (runs) => `fails in ${runs.map(runRef).join(", ")}`,
  show: "Show",
  hide: "Hide",
  comparingRuns: (n) => `Comparing ${n} runs`,
  callId: "Call ID",
  updating: "Updating the comparison",
  simulatorTag: "Simulator",
  simulatorTitle: "Simulated caller · not scored",
  simulatorFix:
    "A caller that won't follow the scenario isn't a test. Fix the scenario's simulator policy, not the agent.",
  environmentTag: "Environment",
  environmentTitle: "Environment broke · not scored",
  environmentFix:
    "The call broke on the environment's side, so it says nothing about the agent. Fix the environment, then run it again.",
  artifactTag: "Evidence",
  artifactTitle: "Evidence missing · not scored",
  artifactFix:
    "Required trial evidence wasn't captured, so it says nothing about the agent. Run it again, or check tool capture if this keeps happening.",
  copyCallId: "Copy call ID",
  full: "Full width",
  exitFull: "Exit full width",
  voice: "Voice",
  chat: "Chat",
  vsRun: (target) => `vs ${runRef(target)}`,
  was: (label) => `was ${label}`,
  subGoals: (met, total) => `${met}/${total} sub-goals`,
  // `better` is null for a run that isn't comparable with the baseline.
  diffSpoken: ({ up, better, text }) =>
    better == null
      ? `${up ? "up" : "down"} ${text}`
      : `${up ? "up" : "down"} ${text}, ${better ? "better" : "worse"}`,
  scenarioColumn: "Scenario",
  openCall: "Open call",
  trial: (n) => `Trial ${n}`,
  edited: "Edited",
  editedHint: "Scenario content differs from the baseline",
  playedEdited: (ordinals) =>
    `${runsNamed(ordinals)} played the edited version`,
  cantVerify: "Can't verify",
  notPinned: (ordinals) =>
    `Can't check ${runsNamed(ordinals)} against the baseline's scenario version`,
  cantVerifyHint:
    "Only one side was pinned to a scenario version, so we can't tell whether it played the same scenario as the baseline.",
  openRow: (name) => `Open calls for ${name}`,
  // A run of a split compares with the baseline only on the same split of the same versions.
  notComparable: (ordinals) =>
    `${runsNamed(ordinals)} ran other versions or another split than the baseline, so ${
      ordinals.length > 1 ? "their" : "its"
    } results don't show better or worse.`,
  showTrials: "Show trials",
  hideTrials: "Hide trials",
  prevScenario: "Previous scenario (↑)",
  nextScenario: "Next scenario (↓)",
};

const SPLIT_NAMES = { train: "Train", test: "Test" };

// The lock a run ran under and the split it ran: "Lock 2026.11.1 · Test".
export const lockedVersionSplitLabel = (lockedVersion, split) =>
  [lockedVersion?.label && `Lock ${lockedVersion.label}`, SPLIT_NAMES[split]]
    .filter(Boolean)
    .join(" · ");

// The same, inside a line of lowercase pieces: "lock 2026.11.1 · test".
export const lockedVersionSplitInline = (lockedVersion, split) =>
  [lockedVersion?.label && `lock ${lockedVersion.label}`, split]
    .filter(Boolean)
    .join(" · ");

// The run's agent is not the one its environment version was built with.
const shortVersion = (prefix, label) => {
  const number = /^v(\d+)$/i.exec(label || "")?.[1];
  if (number) return `${prefix}${number}`;
  return label ? `${prefix} ${label}` : null;
};
export const agentDiffersTag = (agentLabel, envLabel) => {
  const agent = shortVersion("A", agentLabel);
  const env = shortVersion("E", envLabel);
  return agent && env
    ? `${agent} differs from ${env}`
    : "Agent differs from its environment version";
};
export const agentDiffersHint = (agentLabel, envLabel) =>
  agentLabel && envLabel
    ? `This run used agent ${agentLabel}. Environment ${envLabel} was built from a different agent version, so compare its results with older runs carefully.`
    : "This run used a different agent version than the one its environment version was built from, so compare its results with older runs carefully.";

// The review of unsaved changes, before they become a version.
const SAVE_KIND = {
  spec: "Environment spec edit",
  environment: "Environment edit",
  scenarios: "Scenario edit",
};
const SAVE_TARGET = { environment: "environment", suite: "scenarios" };
const scenarioWord = (n) => `${n} scenario${n === 1 ? "" : "s"}`;
const affectedWord = (n) => `${n} affected scenario${n === 1 ? "" : "s"}`;
export const REVIEW_COPY = {
  title: "Review changes",
  // `named` is the version's number and name; its number alone is enough the second time.
  subtitle: (n, piece, named, label) =>
    `${n} edit${n === 1 ? "" : "s"} since ${named ? `${SAVE_TARGET[piece]} ${named}` : "the saved version"}. Untick any you don't want. Runs use ${label || "the saved version"} until you save.`,
  emptyTitle: "Nothing waiting",
  emptyBody: "Every edit is saved.",
  loadError: "Couldn't load the changes",
  loadErrorBody: "Your edits are still there. Try again in a moment.",
  refreshError:
    "Couldn't refresh the changes. What's shown may be out of date.",
  retry: "Try again",
  announced: {
    accepted: (summary) => `Accepted: ${summary}`,
    rejected: (summary) => `Rejected: ${summary}`,
    restored: (summary) => `Restored: ${summary}`,
    undecided: (summary) => `Undecided: ${summary}`,
    bulk: (decision, n) =>
      `${decision === "accepted" ? "Accepted" : "Rejected"} ${n} change${n === 1 ? "" : "s"}`,
  },
  allAccepted: "Accepted all remaining changes",
  groupTitle: (label, n) => `${label} · ${n}`,
  noSource: "Source not recorded",
  fromChat: "From the builder chat",
  fromFile: (name) => `From ${name || "an imported file"}`,
  fileRow: (row) => `row ${row}`,
  byHand: "By hand",
  fromUpdate: "From an agent update",
  openInChat: "Open in chat",
  openFile: (name) => `Open ${name}`,
  open: "Open",
  accept: "Accept",
  reject: "Reject",
  accepted: "Accepted",
  rejected: "Rejected",
  change: "Reject instead",
  validateFirst: "Checks the changes before you save.",
  restore: "Restore",
  rejectBlocked: (title) => `"${title}" needs this. Reject that one first.`,
  restoreBlocked: (title) =>
    `This needs "${title}", which is rejected. Restore that one first.`,
  acceptAll: "Accept all",
  acceptRemaining: "Accept all remaining",
  accepting: "Accepting…",
  pending: "Pending",
  includedLine: (included, total) => `${included} of ${total} included`,
  // The control that shows where a change stands and opens its menu.
  decisionLabel: (state, summary) =>
    summary
      ? `${state}: ${summary}. Change decision`
      : `${state}. Change decision`,
  includeChange: (summary) => `Include ${summary}`,
  includeGroup: (label) => `Include all ${label}`,
  moreActions: "More actions",
  discardAllMenu: "Discard all changes…",
  heldInGroup: (n, decision) =>
    decision === "rejected"
      ? `${n} stay${n === 1 ? "s" : ""} in: another change needs ${n === 1 ? "it" : "them"}.`
      : `${n} stay${n === 1 ? "s" : ""} out: ${n === 1 ? "it needs" : "they need"} a change that is rejected.`,
  progress: ({ total, accepted, rejected, undecided }) =>
    [
      `${total - undecided} of ${total} decided`,
      accepted && `${accepted} accepted`,
      rejected && `${rejected} rejected`,
      rejected && "restore any until you save",
    ]
      .filter(Boolean)
      .join(" · "),
  saveWaiting: (n) =>
    `Accept or reject the ${n} change${n === 1 ? "" : "s"} still waiting first.`,
  saveAllRejected: "Every change is rejected. Discard all puts the world back.",
  reviewAndSave: "Review and save",
  showChange: "Show the change",
  hideChange: "Hide the change",
  andMore: (n) => `and ${n} more`,
  rechecked: (n) => `Re-tests ${scenarioWord(n)}.`,
  showWhich: "Show which",
  hide: "Hide",
  // A plain save names the version only if asked; a validated one needs a name.
  nameLabel: (optional) =>
    optional ? "Name this version (optional)" : "Name this version",
  nameNeeded: "Name the version to save it.",
  scenariosValidating:
    "Scenarios are being validated. Save waits until it finishes.",
  nameTooLong: (max) => `Use ${max} characters or fewer.`,
  namePlaceholder: "For example: Refund window from the 2026 policy",
  discardAll: "Discard all",
  discardTitle: (n) => `Discard ${n} edit${n === 1 ? "" : "s"}?`,
  discardBody: (piece, label) => {
    const saved = label
      ? `${SAVE_TARGET[piece]} ${label}`
      : "the saved version";
    return piece === "suite"
      ? `The scenarios go back to ${saved} as they were saved. This can't be undone.`
      : `The world goes back to ${saved} as it was saved. This can't be undone.`;
  },
  discard: "Discard",
  saveLine: ({ kind, rechecked }) =>
    `${SAVE_KIND[kind]} → new version · ${scenarioWord(rechecked)} rechecked`,
  runsKept: (label) => `Runs on ${label} stay on ${label}.`,
  // The hand edits waiting in the environment draft, each undone on its own.
  handEdits: {
    title: "Edits by hand",
    madeBy: (name, when) => [name, when].filter(Boolean).join(" · "),
    undo: "Undo",
    undoNamed: (summary) => `Undo ${summary}`,
    undoFailed: "Couldn't undo this edit. Try again in a moment.",
  },
  save: "Save version",
  validate: "Validate",
  validateCount: (n) => `Validate ${n} change${n === 1 ? "" : "s"}`,
  validating: "Validating…",
  saved: "Saved as a new version.",
  notActive: (n) =>
    `${n} scenario${n === 1 ? "" : "s"} won't run yet. Their reasons are on the Scenarios tab.`,
  dismissed: (detail) => `Dismissed: ${detail}`,
  failed: "Couldn't apply",
  failedMeta: ({ source_id: id, source_name: source = id, scenarios }) => {
    let held = "no scenario depends on it";
    if (scenarios?.length) {
      const more =
        scenarios.length > 3 ? ` and ${scenarios.length - 3} more` : "";
      held = `holds up ${scenarios.slice(0, 3).join(", ")}${more}`;
    }
    return [
      source && `From ${source}`,
      held,
      "the rest of the draft saves without it",
    ]
      .filter(Boolean)
      .join(" · ");
  },
  fix: "Fix",
  fixIn: (name) => `Fix in ${name}`,
  fixes: { supply: "Supply the records", attach: "Attach a file" },
  dismiss: "Dismiss",
  viewIn: (name) => `View in ${name}`,
  undo: "Undo",
  dismissedCount: (n) => `${n} dismissed`,
  show: "Show",
  bringBack: "Bring back",
  rejectedEdits: (n) => `${n} rejected edit${n === 1 ? "" : "s"}`,
  checkFirst: (n) => `Check the ${affectedWord(n)} before you save`,
  checking: (n) => `Checking ${affectedWord(n)}…`,
  checked: (n) => `${affectedWord(n)} checked, all pass`,
  runChecks: "Run checks",
  runChecksFirst: "Run the affected scenario checks first.",
  comparability: ({ rechecked, exact }) =>
    `${scenarioWord(rechecked)} pair with past runs as Rechecked if their gates pass, outdated if not; ${exact} compare exactly. Agent, scenario set and evals don't move.`,
  unsavedEdits: (n) => `${n} unsaved edit${n === 1 ? "" : "s"}`,
  unsavedEditsUncounted: "Unsaved edits",
  couldntApply: (n) => `${n} change${n === 1 ? "" : "s"} couldn't apply`,
  sampleSaved: "Sample data: nothing was saved.",
  sampleDiscarded: "Sample data: nothing was discarded.",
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

export const SUPPORTED_AGENTS_DOCS_HREF =
  "https://docs.futureagi.com/docs/environments/reference/supported-agents";
export const TOOL_SHAPES_DOCS_HREF = `${SUPPORTED_AGENTS_DOCS_HREF}#tool-shapes`;

export const HELD_END_COPY = {
  canceled:
    "Stopped before it started, while the agent version was being checked",
  failed: "Never started: the agent version failed its check",
};

export const REPLACED_ENV_COPY = {
  title: "Delete the stopped environment?",
  body: "stopped, and this build replaces it. Deleting it removes it and everything derived from it (scenarios, personas, evals, and run history). This cannot be undone.",
  keep: "Keep it",
  confirm: "Delete",
};

export const FAILURE_ATTRIBUTION_COPY = {
  badge: "Build stopped",
  needsInputBadge: "Needs input",
  agentCodeBadge: "Issue in your agent code",
  agentConfigBadge: "Configuration issue",
  titles: {
    outside_scope: "This agent isn't supported yet",
    user_actionable: "Your repo needs a change",
    platform_internal: "Something went wrong on our side",
    canceled: "Build stopped",
  },
  fallbacks: {
    outside_scope:
      "This agent isn't supported yet. Changing the repo won't fix this today.",
    user_actionable:
      "Your repo needs a change before we can build this environment.",
    platform_internal:
      "Something went wrong on our side. Retrying usually works.",
    canceled: "You stopped the build before it finished.",
  },
  whatWeSupport: "What we support",
  whatWeSupportHref: SUPPORTED_AGENTS_DOCS_HREF,
  toolShapes: "Supported tool shapes",
  toolShapesHref: TOOL_SHAPES_DOCS_HREF,
  // A Clone & rewire repo with more than one HTTP service. A resume reuses the same settings,
  // so the fix is a new build with the field set.
  capabilityHint: {
    before: "Start a new build with ",
    field: "Public HTTP capability",
    after: " set to the one that serves your tools.",
  },
  newBuild: "New build",
  answerQuestion: "Answer question",
  copyRef: "Copy reference",
  copiedRef: "Copied",
  sentence: {
    needsInput:
      "The build paused because required inputs are missing. Earlier steps are saved.",
    agentCode:
      "Your agent code ran into an error during the build. Fix the issue in your code and rebuild.",
    agentConfig:
      "Your agent configuration needs to be updated before the build can finish.",
    worldCheck:
      "A tool didn't answer truthfully, so the world wasn't finished.",
    toolUntruthful: (tool) =>
      `${tool} didn't answer truthfully, so the world wasn't finished.`,
    toolNotBound:
      "We couldn't connect your agent's tools to the test world. Change the unbindable tools to a shape the world can bind, then build again.",
    world: "The world couldn't be written for every use case.",
    scenarios: "Some use cases got no scenario that passed all three checks.",
    checks: "Couldn't reach your agent.",
    agent: "Couldn't read the agent.",
    checksOther: "The release checks didn't finish.",
    ours: "An issue occurred while building. Nothing you set up was lost.",
    canceled: "You stopped the build before it finished.",
  },
  checkConnection: "Check the connection",
  newerVersion: {
    available: (label) => `A newer agent version (${label}) is available`,
    tryOn: (label) => `Try again on ${label}`,
    checking: (label) => `Checking ${label}`,
    checkingTip: (label) =>
      `Reading ${label} to see what the build can keep. This takes a minute.`,
    keepTip: (steps) => `Keeps your approved design and runs ${steps} again.`,
    startOverNote: "Its tools or rules changed, so the build starts over.",
    confirmTitle: (label) => `Try again on ${label}?`,
    confirmContent: (steps, redesign) =>
      `These steps run again: ${steps}.${
        redesign
          ? " The new design waits for your approval before the world is written."
          : ""
      }`,
    confirm: "Try again",
    failed: "Couldn't start the build again. Try again in a moment.",
    unnamed: "the newer version",
    steps: {
      reading: "reading the agent",
      design: "the design",
      world: "the world",
      scenarios: "the scenarios",
      validation: "validation",
      checks: "the release checks",
    },
  },
  startOver: "Start over from step 1",
  retry: {
    default: "Try again",
    start: (readsAgent) =>
      readsAgent ? "Try again from the start" : "Try again from the world",
    world: "Resume from world",
    scenarios: "Resume from scenarios",
    validation: "Resume from validation",
    checks: "Try again from the checks",
  },
  retryTip: {
    start: (readsAgent) =>
      readsAgent
        ? "Reads the agent and builds again."
        : "Builds again from your approved design.",
    world: "The agent contract is kept; resumes directly at world generation.",
    scenarios:
      "The agent contract and world are kept; resumes directly at scenario generation.",
    validation:
      "Reading, world, and scenarios are kept; resumes directly at validation.",
    checks:
      "The world and scenarios are kept; the build starts again at the release checks.",
  },
  missingInput: {
    submitLabel: (stage) => {
      if (stage === "world") return "Validate & resume from world";
      if (stage === "scenarios") return "Validate & resume from scenarios";
      if (stage === "validation") return "Validate & resume from validation";
      if (stage === "checks") return "Validate & resume from checks";
      return "Validate & continue build";
    },
    submitting: "Validating inputs…",
    secretHint:
      "Stored encrypted in a new agent version. Values are never saved in build logs.",
    uploadFile: "Upload credential file",
    replaceFile: "Replace file",
    uploadedFile: (name) => `Uploaded ${name}`,
    uploadFailed:
      "Couldn't upload the credential file. Check the file and try again.",
    validationFailed:
      "Please fix the highlighted fields before resuming the build.",
    requestFailed: "Couldn't resume the build. Try again.",
    resumedToast: (stage, versionNumber) => {
      const stagePart =
        stage && stage !== "start"
          ? `Resuming from ${stage}`
          : "Continuing build";
      return versionNumber
        ? `Inputs validated · Created agent version v${versionNumber} · ${stagePart}.`
        : `Inputs validated · ${stagePart}.`;
    },
  },
  codeIssueHeading: "Error from your agent",
  logTitle: (step, no, total) => `Build log · ${step} (step ${no} of ${total})`,
  canceledLog: "Stopped by you.",
  showDetails: "Show details",
  hideDetails: "Hide details",
  retryFailed: "Couldn't start the build again. Try again.",
};

// Backwards-compatible alias for existing callers and tests.
export const BUILD_STOPPED_COPY = FAILURE_ATTRIBUTION_COPY;

export const BUILD_QUESTION_COPY = {
  badge: {
    waiting: "Action needed",
    parked: "Build paused",
  },
  types: {
    supply_missing_env_var: {
      title: (name) => `${name} is needed to run your agent`,
      body: (name, evidence) =>
        evidence
          ? `Your code reads ${name} at ${evidence}, but it isn't set. Add it and the build continues from where it stopped.`
          : `Your code reads ${name}, but it isn't set. Add it and the build continues from where it stopped.`,
      secretHelper:
        "Stored encrypted. Never shown to the build agent or in logs.",
      primarySecret: "Add and continue",
      primaryNonSecret: "Continue",
      placeholderSecret: "Paste the secret value",
      placeholderNonSecret: "Enter value",
    },
    choose_entrypoint: {
      title: "Which file starts your agent?",
      body: "We found more than one way to start it.",
      primary: "Continue",
    },
    choose_build_override: {
      python_version: {
        title: "Pick a Python version",
        body: "Your project doesn't build on the default version.",
        primary: "Continue",
      },
      node_lockfile: {
        title: "package-lock.json is out of date",
        body: "Choose how to install Node dependencies.",
        primary: "Continue",
        optionLabels: {
          use_committed: "Keep the committed lockfile",
          ignore_and_resolve:
            "Install from package.json and ignore the lockfile",
        },
      },
      python_extras: {
        title: "Include optional dependencies?",
        body: "Select the optional dependencies to include.",
        primary: "Continue",
      },
      fallback: {
        title: "Choose a build option",
        body: "Select how the build should continue.",
        primary: "Continue",
      },
    },
  },
  warmBanner: (mmss) =>
    `The build resumes the moment you answer (${mmss} left).`,
  warmExpiredBanner:
    "The build is pausing and will resume as soon as you answer.",
  parkedBanner:
    "Build paused. Answer any time in the next 7 days; it picks up from where it stopped.",
  parkedExpires: (dateText) => `Available until ${dateText}.`,
  stopBuild: "Stop build",
  composerBuildFrozen: "Chat opens when the build finishes.",
  buildInProgressNotice:
    "You can chat again once the build finishes. Answer the question above or stop the build.",
};

export const TAB_UNAVAILABLE_COPY = {
  runs: "Runs opens once this environment has a run. Showing the Overview.",
  improvements:
    "Epochs opens once an Epoch has run here. Showing the Overview.",
  versions: "History is off for this environment. Showing the Overview.",
  "rl-training":
    "Training runs opens once RL training is set up here. Showing the Overview.",
  actors: "This environment has no actors to show. Showing the Overview.",
};

export const TAB_WAITING_COPY = {
  now: (phase, tab) => `${phase}… ${tab} opens once it's written.`,
  next: (tab, phase) => `${tab} opens after ${phase.toLowerCase()}.`,
};

export const STOPPED_NOTE_COPY = {
  text: (step) => `Not written. The build stopped at ${step}.`,
  neverStarted: "Not written. The build never started.",
  tip: (reason) => `${reason} The strip at the top says what to do next.`,
  why: "Why it stopped",
};

export const TAB_SKELETON_COPY = {
  world: {
    graph: "Capability graph",
    graphSub: "Tools, flows, personas and guardrails as one picture",
    tools: "Tools",
  },
  contract: {
    rules: "Rules",
    addRule: "Add rule",
    useCases: "Use cases",
    addUseCase: "Add use case",
  },
  actors: {
    add: "Add actor",
    title: "Actors",
    everyRun: "In every run",
    callerSide: "On the caller's side",
    inWorld: "In the world",
    connect: "How they connect",
    connectSub: "Who can reach whom in a run",
  },
  scenarios: {
    search: "Search scenarios by name, task or use case…",
    filter: "Filter",
    display: "Display",
    add: "Add",
    columns: {
      pick: "",
      no: "#",
      scenario: "Scenario",
      persona: "Persona",
      situation: "Situation",
    },
  },
  evals: {
    suggested: "Suggested for this environment",
    addAll: "Add all",
    add: "Add",
    added: "Added evaluations",
  },
};
