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
  by: (name: string) => `by ${name}`,
  // Making a version the default; the move itself rebuilds nothing.
  makeDefault: {
    action: "Make default",
    actionFor: (label: string) => `Make ${label} the default`,
    title: (label: string, piece: string) =>
      `Make ${label} the default ${piece}?`,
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
      action: (piece: string, label: string) =>
        `Roll back to ${piece} ${label}`,
      title: (piece: string, label: string) =>
        `Roll back to ${piece} ${label}?`,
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
    previousNamed: (label: string) => `Its previous version (${label})`,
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
    scenarios: (label: string, n: number) =>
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
    restored: "Restored",
    scenariosAdded: "Scenarios added",
    scenariosRestored: "Scenarios restored",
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
    changedGroup: (words: string[], n: number) =>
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
      scenariosSub: (n: number) =>
        `${n} scenario${n === 1 ? "" : "s"} in this version`,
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
