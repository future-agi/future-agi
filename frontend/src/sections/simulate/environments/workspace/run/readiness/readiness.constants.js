const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
const LINES_CHANGED = "These lines changed. Re-check, then try again.";

export const READY_TO_RUN_COPY = {
  title: "Ready to run",
  cantStartTitle: "Can't start",
  nothingCanRun: "Nothing picked can run",
  runHeld: "Held until resolved",
  blockers: (n) =>
    n ? `${plural(n, "blocker", "blockers")} to fix` : "No blocker",
  namesMore: (n) => `and ${n} more`,
  recheck: "Re-check",
  checking: "Checking…",
  checkingPair: "Checking these versions together…",
  // The toast when a check of these picks ends failed.
  checksFailed: (n) =>
    `${n > 1 ? `${n} checks failed` : "The check failed"}. The fix is in Ready to run.`,
  areas: {
    pair_check: "Versions work together",
    start_and_message: "Starts and replies",
    tool_binding: "Tools wired to the test world",
    reset: "World resets",
    cancellation: "Run can be stopped",
    evidence: "Evidence the checks need",
    grading: "Grading coverage",
  },
  states: {
    unchecked: "Not checked yet for these versions · re-check",
    checking: "Checking these versions · runs wait until it finishes",
    failed: (reason) =>
      `Last check failed${reason ? `: ${reason}` : ""} · runs wait until a check passes`,
    // The server's reason already says runs go ahead.
    ours: (reason) =>
      reason
        ? `Check unavailable: ${reason}`
        : "Check unavailable on our side · runs aren't held",
    retry: "The last check didn't finish · re-check",
    unavailable: "These versions can't be checked right now",
    alreadyChecked: "Already checked with these versions, nothing to redo",
    refused: (reason) =>
      `The check couldn't start${reason ? `: ${reason}` : ""}`,
  },
  affected: (n) => `${n} affected`,
  blockedCount: (n) => `${n} blocked`,
  details: (label) => `Details for ${label}`,
  // The labels of an opened line's rows.
  grid: {
    saw: "What we saw",
    fix: "Fix",
    would: "Once fixed",
    waits: "Waits on it",
    checks: "What it checks",
    lastCheck: "Last check",
    why: "Why again",
  },
  // What each area's check looks at, for an opened re-check line.
  checks: {
    start_and_message:
      "The agent starts in the test world and answers a first message.",
    tool_binding: "Each tool call lands in the test world, not production.",
    reset: "The world goes back to its seeded state between scenarios.",
    cancellation: "A run can be stopped part way through.",
    evidence: "The run records what the scenario checks need to read.",
    grading: "Each scenario has a check that can grade it.",
  },
  saveAndRecheck: "Save and re-check",
  credentialsNote:
    "Only these values change; everything else on the agent keeps its value. Saving checks the pair again.",
  recheckPair: "Re-check this pair",
  retryAgent: "Retry the agent's start",
  openAgentVersions: "Open agent versions",
  moreReady: (labels, all) =>
    `${all ? "All ready" : "Also ready"}: ${labels.join(", ")}`,
  notGradable: (n) =>
    `${plural(n, "scenario has", "scenarios have")} no check that can grade it`,
  // The run plan's Readiness row: one word or count for the whole check.
  rowLabel: "Readiness",
  summary: {
    ready: "Ready",
    checking: "Checking…",
    unchecked: "Not checked yet",
    failed: "Last check failed",
    refused: "The check couldn't start",
    ours: "Check unavailable",
    retry: "The last check didn't finish",
    unavailable: "Can't be checked right now",
    blockers: (n) => plural(n, "blocker", "blockers"),
    toLook: (n) => `${plural(n, "line", "lines")} to re-check`,
    noVersions: "No versions yet",
    loadError: "Couldn't check",
    unknownPicks: "Not checked: some picked scenarios aren't in this version",
    nothingPicked: "Pick scenarios to check",
    cantStart: "Can't start",
    willRunOf: (n, of) => `${n} of ${of} will run`,
    allWillRun: (n) => `All ${n} will run`,
  },
  // Verdict when running is 0 but Run still acts on unproved scenarios via selection.next.
  nextVerdict: {
    validate_first: { title: "Run will validate first", role: "info" },
    run_unvalidated: { title: "Will run unvalidated", role: "warning" },
  },
  // After the verdict, in grey: what's still to know about the check.
  verdictRest: {
    failed: "the last check failed",
    allHeld: (n) => `all ${n} picked scenarios are held back`,
    unchecked: "not checked for these versions yet",
    ours: "the check couldn't run on our side, so nothing is held",
    unavailable: "the check couldn't run on our side, so nothing is held",
    retry: "the last check didn't finish",
  },
  tryAgain: "Try again",
  loadError: "Couldn't check whether these versions are ready to run.",
  noVersions: "Ready to run starts once this environment has versions.",
  groups: {
    needs_you: "Needs you",
    builder: "Builder chat can fix",
    recheck: "Re-check to confirm",
  },
  groupHints: {
    needs_you: "Only you can change these",
    builder: "The builder chat can make these changes",
    recheck: "Checking again settles these",
  },
  selectAll: "Select every line the builder chat can fix",
  selectLine: (label) => `Fix ${label.toLowerCase()} with the builder chat`,
  // Fixed labels: the group's header carries the count.
  sendSelected: "Fix with builder chat",
  // With nothing new ticked, the button says the fix is under way.
  addSelected: (count) => (count ? "Add to this fix" : "Fixing…"),
  fixOne: "Fix just this one",
  addOne: "Add just this one to the fix",
  fixLoadError: "Couldn't read the fix in progress.",
  // A fix saved from these versions: where its changes went.
  fixedIn: ({ environment, suite }) =>
    `Fixed in ${[
      environment && `environment ${environment.label}`,
      suite && `scenarios ${suite.label}`,
    ]
      .filter(Boolean)
      .join(" and ")}`,
  fixFinishing:
    "The fix is saving and checking its changes. Add more lines when it finishes.",
  fixRefused: {
    unsaved_changes:
      "Save or discard the unsaved changes first, then try again.",
    fix_running: "A fix is already running for this environment.",
    chat_unavailable: "The builder chat isn't available for this environment.",
    nothing_to_fix:
      "Nothing left for the chat to fix here. Re-check to see the latest.",
    fix_needs_defaults:
      "Fix works on the default versions. Pick the defaults to fix.",
    rebuild_running:
      "A rebuild is running for this environment. Fix when it finishes.",
    fix_waiting:
      "The builder is waiting on your answer in the chat. Answer it, then try again.",
    fix_disabled: "Fixing from the run plan isn't switched on here.",
    fix_rows_unknown: LINES_CHANGED,
    fix_group_unsupported: LINES_CHANGED,
    default: "Couldn't start the fix. Try again in a moment.",
  },
  sendsToChat: "Sends this to the builder chat",
  chatFixing: (labels) =>
    labels.length ? `Fixing: ${labels.join(", ")}` : "Fixing",
  chatFollow: "follow it in the builder chat",
  goToChat: "Go to chat",
  progress: {
    queued: "Queued",
    fixing: "Fixing…",
    waiting_on_you: "Waiting on you",
    waiting_on_other: (label) =>
      `Waiting on ${(label || "another line").toLowerCase()}`,
    fixed: "Fixed",
    could_not_fix: "Couldn't fix",
  },
};

export const RUN_PLAN_COPY = {
  title: "Run plan",
  collapse: "Collapse run plan",
  expand: "Expand run plan",
  close: "Close",
  subtitle: (envName, envLabel) =>
    [envName, envLabel && `environment ${envLabel}`]
      .filter(Boolean)
      .join(" · "),
  trialsLabel: "Trials per scenario",
  scenariosTitle: "Scenarios",
  cantRunHere: (n) => `${n} can't run here`,
  // On a scenario the run still sends: the backend blocks only these tools' calls.
  callsBlocked: (tools) => `Calls to ${tools.join(", ")} are blocked`,
  heldCount: (n) => `${n} held back`,
  selectEvery: "Select every scenario that can run",
  searchScenarios: "Search scenarios",
  noMatch: "No scenario matches",
  matchesHeld: "Every match is held back or can't run here. See below.",
  nothingUntilFixed: "Nothing can run until what's held back below is fixed",
  nothingRuns: "Nothing can run yet",
  heldTitle: "Held back",
  heldNoteSelected: (n) => `${n} selected · never sent, recorded as not run`,
  heldNoteNone: "can't run for these versions",
  selectedTag: "selected",
  howToFix: "How to fix",
  cantRunTitle: (label) =>
    label ? `Can't run on environment ${label}` : "Can't run here",
  cantRunNote: "not part of this run",
  noneSelected: "Pick at least one scenario to run.",
  evaluationsLabel: "Evaluations",
  addEvaluation: "Add evaluation",
  noEvaluations: "None added",
  evaluationsTip: "The scenarios' own checks always run.",
  evaluationsSuggestedTip:
    "Dashed ones are suggested for this environment and score the run only if you add them. The scenarios' own checks always run.",
  suggestedTip: (description) =>
    description
      ? `Suggested for this environment · ${description}`
      : "Suggested for this environment",
  addSuggested: (name) => `Add ${name}`,
  addSuggestedFailed: "Couldn’t save the evaluation. Try again.",
  participantsLabel: "Participants",
  participants: (agent, n) =>
    `${agent || "The agent"} + ${n} ${n === 1 ? "worker" : "workers"}`,
  viewWorkers: "View workers",
  seedLabel: "Random seed",
  seedHelper:
    "Use the same number to get the same variations in every run. Leave empty for new variations each time.",
  seedInfoLabel: "About the random seed",
  seedDetail:
    "Runs with seed 42 start every scenario from the same world data, so results can be compared fairly. Replies from the agent and the simulated user can still differ.",
  seedNew: "New",
  cantRunYet: "Can't be run yet",
  waiting: "Checking…",
  trialsTotal: (scenarios, trials) =>
    `× ${scenarios} ${scenarios === 1 ? "scenario" : "scenarios"} = ${scenarios * trials} ${scenarios * trials === 1 ? "conversation" : "conversations"}`,
  // The version pickers' labels.
  pickers: {
    agent: "Agent",
    environment: "Environment",
    suite: "Scenarios",
  },
  // The builder chat's card when a fix ends.
  fixEnd: {
    openPlan: "Open run plan",
    review: "Review and start run",
  },
  draftFix: "The fixes are in unsaved changes. Save them to run them.",
  draftStale:
    "These unsaved changes started from an older version. Discard them on the page, or ask chat to make them again.",
  reviewChanges: "Review changes",
  switchTo: (piece, label) => `The fixes are in ${piece} ${label}.`,
  switchReady: (running, requested) =>
    `${running} of ${requested} will run there.`,
  switchVersion: (label) => `Switch to ${label}`,
  keepVersion: "Keep this version",
};
