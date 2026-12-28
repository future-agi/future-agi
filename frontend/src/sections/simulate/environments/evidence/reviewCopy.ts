import type {
  ObserveKind,
  ReasonCode,
} from "src/api/simulate-environments/evidenceReview";
import { MAX_IMPORT_SOURCES } from "src/api/simulate-environments/evidenceReview";

// What the Observe hand-off, the in-drawer "From production" picker, drafting
// and the import review say. One term per thing, as evidence.constants.js:
// an "import" holds "cases"; the builder "drafts" each; a person "adds" drafts
// to the suite. Strings marked [ours] have no design string; Vel reviews them.

const plural = (n: number, word: string) =>
  `${n.toLocaleString("en-US")} ${word}${n === 1 ? "" : "s"}`;

export const KIND_NOUN: Record<ObserveKind, string> = {
  session: "session",
  trace: "trace",
  call: "call",
};

export const HANDOFF_COPY = {
  // [ours]
  viewer: "Viewers can't add scenarios to an environment.",
  notSpans: "A test needs whole conversations. Switch to Traces to pick them.",
  loading: "Finding this project's environments…",
  loadError: "Couldn't load this project's environments.",
  retry: "Retry",
  addTo: (name: string) => `Add to ${name}`,
  testsLine: (agentName: string | null, versionLabel: string | null) =>
    [agentName ? `Tests ${agentName}` : null, versionLabel]
      .filter(Boolean)
      .join(" · "),
  multipleAgentsNote: "Linked to multiple agents — check which agent you pick.",
  // A1-L, [ours]
  linkTitle: "Add to an environment's scenarios",
  linkBody:
    "This project isn't linked to an agent yet. Pick the agent whose production traffic this is, and we'll link it.",
  agentLabel: "Agent",
  agentPlaceholder: "Choose an agent",
  linkAndContinue: "Link and continue",
  moveLink: (agent: string, project: string) =>
    `${agent} takes production traffic from ${project} now. Linking this project moves it here, and ${project} stops feeding its environments.`,
  moveAndContinue: "Move the link and continue",
  noAgent: "No agent with an environment can take this project yet.",
  noAgentBody:
    "Build an environment for a code agent first, then link this project to that agent.",
  agentsError: "Couldn't load your agents.",
  linkError: "Couldn't link that project",
  close: "Close",
  noReadyEnvBody: (agent: string) =>
    `${agent} is linked to this project, but it doesn't have a Ready environment yet. Build an environment to turn production traffic into scenarios.`,
  existingNotReadyBody: (agent: string, envName: string, status?: string) =>
    status === "failed" || status === "stopped" || status === "cancelled"
      ? `${agent} is linked to this project, but ${envName} stopped before finishing. Open it to rebuild, or build a new environment.`
      : `${agent} is linked to this project, and ${envName} is still building. Wait for it to finish, or build a new environment.`,
  unlinkedNotReadyBody: (envName: string, status?: string) =>
    status === "failed" || status === "stopped" || status === "cancelled"
      ? `This project's environment ${envName} stopped before finishing. Open it to rebuild, or build a new environment.`
      : `This project's environment ${envName} is still building. Wait for it to finish, or build a new environment.`,
  buildEnvironment: "Build environment",
  openEnvironment: (name: string) => `Open ${name}`,
  blockedTitle: (itemLabel: string) => `Couldn't add ${itemLabel}`,
  blockedFailedBody: (itemLabel: string) =>
    `This environment's build stopped before it became Ready, so ${itemLabel} couldn't be added. Open Overview to rebuild it, or build a new environment.`,
  blockedBuildingBody: (itemLabel: string) =>
    `This environment is still building, so ${itemLabel} couldn't be added yet. Check progress on Overview and try again once it's Ready.`,
  blockedLockedBody: (itemLabel: string, reason: string) =>
    `${itemLabel[0].toUpperCase()}${itemLabel.slice(1)} couldn't be added here. ${reason}`,
  goToOverview: "Go to Overview",
  buildNewEnvironment: "Build new environment",
};

export const OBSERVE_COPY = {
  title: "From production",
  // [bundle, reworded]
  subtitle: (project: string, kind?: ObserveKind) => {
    const noun = kind ? `${KIND_NOUN[kind]}s` : "sessions, traces or calls";
    return `Observe project ${project} · pick the exact ${noun} — personal data is replaced before anything is saved`;
  },
  kinds: { session: "Sessions", trace: "Traces", call: "Calls" } as Record<
    ObserveKind,
    string
  >,
  search: "Search by id, name or message",
  picked: (k: number, m: string) =>
    `${k.toLocaleString("en-US")} of ${m} picked`,
  inRange: (m: string, kind: ObserveKind) =>
    `${m} ${KIND_NOUN[kind]}${m === "1" ? "" : "s"} in this range`,
  selectAll: (m: string) => `Select all ${m} matching`,
  allMatching: (m: string, kind: ObserveKind) =>
    `Every ${KIND_NOUN[kind]} matching, ${m}`,
  clearSelection: "Clear selection",
  preselected: (k: number) => `${k.toLocaleString("en-US")} picked in Observe`,
  // Handed over by an Insights topic, whose picks are listed alone first.
  fromTopic: (name: string) => `from the topic “${name}”`,
  // Others were picked too: a live topic's page counts its own alone.
  beyondTopic: (k: number, name: string, live: boolean) => {
    if (!k) return `none from the topic “${name}”`;
    const counts = live
      ? `, whose page counts only ${k === 1 ? "that one" : "those"}`
      : "";
    return `${k.toLocaleString("en-US")} from the topic “${name}”${counts}`;
  },
  showAll: (kind: ObserveKind) => `Show all ${KIND_NOUN[kind]}s`,
  showPicks: (k: number) => `Show the ${k.toLocaleString("en-US")} handed over`,
  traces: (n: number) => plural(n, "trace"),
  failed: "Failed",
  // Its status alone: an agent that logs no error can still have done it wrong.
  noError: "No error",
  alreadyAdded: "Already added",
  alreadyDrafted: "Drafted",
  missingState: "Missing: starting state",
  peek: "Peek",
  hidePeek: "Hide",
  caller: "Caller",
  agent: "Agent",
  moreTurns: (n: number) => `… ${plural(n, "more turn")}`,
  toolFailed: "failed",
  startingRecorded: "Starting state: recorded",
  startingMissing: "Starting state: not recorded",
  openInObserve: "Open in Observe ↗",
  peekError: "Couldn't read this record from Observe.",
  continueWith: (k: number, kind: ObserveKind) =>
    `Continue with ${plural(k, KIND_NOUN[kind])}`,
  pickFirst: (kind: ObserveKind) => `Pick ${KIND_NOUN[kind]}s`,
  // [ours]
  empty: (kind: ObserveKind) => `No ${KIND_NOUN[kind]}s in this range.`,
  noneStored: (k: number, kind: ObserveKind) =>
    k === 1
      ? `This ${KIND_NOUN[kind]} is no longer stored, so it can't become a test.`
      : `None of these ${plural(k, KIND_NOUN[kind])} is stored any more, so none can become a test.`,
  widen: "Last 30 days",
  degraded: "Some results may be missing; narrow the date range.",
  loadError: "Couldn't load this project's traffic.",
  overCap: (kind: ObserveKind) =>
    `An import takes up to ${plural(MAX_IMPORT_SOURCES, KIND_NOUN[kind])}. Narrow the filter or the date range.`,
  countLoading: "Counting the matching rows…",
  // A2-L, [ours]
  notLinkedTitle: (agent: string) =>
    `${agent} isn't linked to an Observe project yet`,
  notLinkedBody:
    "Link the project its production traces land in, and pick them here.",
  linkProject: "Link project",
  hostedBody: (agent: string) =>
    `Turn on observability to record ${agent}'s calls. They show up here once calls come in.`,
  turnOn: "Turn on observability",
  turnOnError: "Couldn't turn on observability",
  noEditRights: "Ask an agent editor to link a project.",
  noAgentTitle: "This environment has no agent to read production traffic from",
  noAgentBody:
    "Production traffic comes from an agent's Observe project. Add scenarios from a dataset or a file instead.",
  agentFallback: "This agent",
};

// C1, [bundle] titles reworded to match Stop.
export const PROGRESS_COPY = {
  drafting: (next: number, total: number) =>
    `Drafting ${next.toLocaleString("en-US")} of ${total.toLocaleString("en-US")}…`,
  stopping: "Stopping after this batch…",
  ready: (total: number) => `${plural(total, "draft")} ready`,
  blocked: (total: number) => `${plural(total, "case")} couldn't be drafted`,
  stopped: (done: number, total: number) =>
    `Stopped — ${done.toLocaleString("en-US")} of ${total.toLocaleString("en-US")} drafted`,
  sub: (shortId: string) =>
    `Import ${shortId} · completed drafts are kept if you stop`,
  // [ours]
  batch: (b: number, total: number, size: number) =>
    `Batch ${b} of ${total} · ${size} at a time · each batch uses credits`,
  rowStatus: {
    drafted: "Drafted",
    drafting: "Drafting…",
    queued: "Queued",
    pending: "Not drafted",
    blocked: "Blocked",
    // Not drafted: another case of this import or of the environment is the
    // same conversation, or its source is gone.
    duplicate: "Same as another one here",
    unavailable: "Source gone",
  } as Record<string, string>,
  stop: "Stop",
  stopping_: "Stopping…",
  stopTip:
    "The batch drafting now finishes and is kept. No more batches start.",
  retryLeft: (k: number) => `Retry the ${k.toLocaleString("en-US")} left`,
  retryWarning: (k: number, batches: number, size: number) =>
    batches > 1
      ? `Drafts ${k.toLocaleString("en-US")} more in ${batches} batches of ${size}. Each batch uses credits. You can stop at any time; drafts already made are kept.`
      : `Drafts ${k.toLocaleString("en-US")} more in one batch. It uses credits.`,
  startRetry: "Start drafting",
  review: (d: number) => `Review ${plural(d, "draft")}`,
  closeSafe: "Drafting goes on if you close this.",
  loadError: "Couldn't read this import's drafting.",
  more: (n: number) => `and ${n.toLocaleString("en-US")} more`,
  // Draft imports strip
  stripDrafting: (done: number, total: number) =>
    `Drafting ${done.toLocaleString("en-US")} of ${total.toLocaleString("en-US")}`,
};

// Each block's reason, as a fixed sentence: builder text never reaches the
// page. [ours]
export const REASON_TEXT: Record<Exclude<ReasonCode, "">, string> = {
  no_starting_state:
    "No starting state was recorded, and you chose to keep such cases blocked.",
  not_drafted:
    "The builder didn't draft it: the evidence was too thin, a tool was missing, or it repeats another case.",
  builder_changed_environment:
    "The environment changed while it was drafted, so the draft no longer fits.",
  drafting_failed:
    "Drafting failed for this batch. Import the evidence again to retry.",
  timed_out:
    "Drafting took too long and stopped. Import the evidence again to retry.",
  unreadable_draft: "The draft couldn't be read back.",
  no_version: "The environment has no saved version to draft against.",
};
export const reasonText = (code?: string | null) =>
  (code && REASON_TEXT[code as Exclude<ReasonCode, "">]) ||
  "This case couldn't be drafted.";

export const REVIEW_COPY = {
  title: "Review imported evidence",
  notDraftedYet: (n: number) =>
    `${plural(n, "case")} ${n === 1 ? "is" : "are"} not drafted yet.`,
  draftWaiting: "Draft them",
  subtitle: (
    n: number,
    kind: string,
    when: string,
    dataset?: string | null,
  ) => {
    if (kind === "dataset")
      return `${plural(n, "row")} from ${dataset || "a dataset"} · imported ${when}`;
    if (kind === "transcript")
      return `${plural(n, "transcript")} · imported ${when}`;
    if (kind === "error_feed")
      return `${plural(n, "situation")} from Error Feed · imported ${when}`;
    if (kind === "failing_case")
      return `${plural(n, "variation")} from ${dataset || "failing cases"} · imported ${when}`;
    return `${plural(n, KIND_NOUN[kind as ObserveKind] ?? "case")} · imported ${when}`;
  },
  // [canvas]
  waiting: (d: number) =>
    `${plural(d, "drafted scenario")} waiting for your review — they join the suite once you add them.`,
  // [ours]
  blockedCallout: (k: number) =>
    `${plural(k, "case")} couldn't be drafted. Open one to see why, then import it again to retry.`,
  include: (title: string) => `Include ${title} in this add`,
  source: (kind: string, id: string) =>
    `${(KIND_NOUN[kind as ObserveKind] ?? "Case").replace(/^./, (c) => c.toUpperCase())} ${String(id).slice(0, 8)}`,
  badge: {
    blocked: "Blocked",
    rejected: "Rejected",
    merged: "Merged",
    added: "Added",
    discarded: "Discarded",
    // [ours]
    duplicate: "Same as another one here",
    unavailable: "Source gone",
  } as Record<string, string>,
  variant: "· generated variant",
  stillDrafting: (size: number) =>
    `Drafting runs ${size} at a time. These join the list as they finish.`,
  mergeSuggest: (s: number) =>
    `${plural(s, "set")} of drafts look like the same situation.`,
  merge: (k: number) => `Merge ${k} — every source is kept`,
  // The selection bar sits in the narrow list pane: the short form.
  mergeTicked: (k: number) => `Merge ${k}`,
  // [ours] A merge can't be undone, so it names its count first.
  mergeConfirmTitle: (k: number) => `Merge ${plural(k, "draft")}?`,
  mergeConfirmBody: (sets: number) =>
    sets === 1
      ? "They become one draft. The first one is kept, with every source attached. A merge can't be undone."
      : `Each of the ${plural(sets, "set")} becomes one draft. The first of each is kept, with every source attached. A merge can't be undone.`,
  mergeConfirm: (k: number) => `Merge ${k}`,
  // Long imports: the list draws a page at a time, [ours].
  showMore: (n: number) => `Show ${n.toLocaleString("en-US")} more`,
  notShown: (n: number) => `${plural(n, "case")} not shown`,
  selectAll: (d: number) => `Select all ${plural(d, "draft")}`,
  selectShown: "Select only the shown drafts",
  empty: "Nothing left to review in this import.",
  pickOne: "Pick a draft to see it.",
  // Right pane
  openInObserve: "Open in Observe ↗",
  openInErrorFeed: "Open in Error Feed ↗",
  openInRun: "Open run ↗",
  openInDataset: "Open in dataset ↗",
  updateEnvironment: "Update environment",
  row: (n: number | string, dataset: string) => `Row ${n} · ${dataset}`,
  remove: "Remove",
  undoRemove: "Undo remove",
  restored: "Draft restored",
  rejectPlaceholder: "Why reject it (kept in the import's history)",
  rejectDraft: "Reject draft",
  cancel: "Cancel",
  reproducingBanner: (done: number, total: number, trials: number) =>
    `Checking ${done.toLocaleString("en-US")} of ${total.toLocaleString("en-US")} drafted scenarios on today's agent (${trials} ${trials === 1 ? "trial" : "trials"} each)…`,
  reproductionHeading: "Check on today's agent",
  reproLabel: (
    status: string,
    failed: number,
    trials: number,
    isFailing: boolean,
  ) => {
    if (status === "running" || status === "pending") return "Checking…";
    if (status === "reproduced")
      return isFailing
        ? `Still fails ${failed}/${trials}`
        : `Reproduced ${failed}/${trials}`;
    if (status === "not_reproduced")
      return isFailing ? "Already fixed" : `Not reproduced 0/${trials}`;
    if (status === "inconclusive") return "Inconclusive";
    return "Check failed";
  },
  recordShows: "What the record shows",
  shows: {
    failure: "Failure",
    success: "Success",
    partial: "Partial evidence",
  },
  showsTip:
    "Set before drafting. To change it, remove this draft and import the source again.",
  evidence: "Evidence",
  evidenceRows: {
    transcript: "Transcript",
    toolCalls: "Tool calls",
    io: "Inputs and outputs",
    artifacts: "Artifacts",
    state: "Before/after state",
  },
  partState: { present: "Present", partial: "Partial", missing: "Missing" },
  evidenceClass: {
    observed: "Exact — the starting state was recorded",
    synthetic:
      "Synthetic — the starting records are made up and labelled on every result: not an exact replay",
    conversation:
      "Conversation only — no starting state, so checks on records are Unmeasured",
  },
  evidenceClassLine: (text: string) => `Evidence class: ${text}.`,
  startingData: "Starting data",
  startingSynthetic:
    "The trace didn't record the data the tools read first. Make it up: We fill in the accounts and records, and label every result as made up.",
  startingConversation:
    "Conversation only — no starting state, so checks on records are Unmeasured.",
  startingObserved: "The starting state was recorded, and the draft seeds it.",
  records: "Records, people and tools",
  record: "Record",
  person: "Person",
  tool: "Tool",
  seeded: (what: string) => `${what} → seeded`,
  actor: (name: string) =>
    name === "caller"
      ? "Caller · simulated person"
      : `${name} · simulated person`,
  inWorld: (tool: string) => `${tool} · answered by the world`,
  notInWorld: "Only exists in production — no world tool",
  personal: "Personal data — what replaces it",
  entities: {
    names: "Names",
    phone_numbers: "Phone numbers",
    emails: "Emails",
    addresses: "Addresses",
    account_numbers: "Account or card numbers",
    other: "Other",
  } as Record<string, string>,
  fakeValue: "Fake value",
  redacted: "Redacted",
  example: (value: string) => `e.g. ${value}`,
  noPersonal: "No personal data found.",
  happened: "What happened — from the trace",
  shouldHappen: "What should happen — from the policy, not the agent's answer",
  checks: "Checks, variations and suite",
  critical: "critical · private",
  supporting: "supporting · private",
  newCheck: "New",
  suite: (name: string) => `Suite: ${name}`,
  noSuite: "No suite — every scenario",
  assumptions: "Assumptions to review — inferred, not observed",
  caseLoadError: "Couldn't read this draft.",
  // Footer
  selected: (k: number, d: number) =>
    `${k.toLocaleString("en-US")} of ${plural(d, "drafted scenario")} selected`,
  addClean: (k: number) => `Add ${k.toLocaleString("en-US")} to the suite`,
  addBeside: (k: number) =>
    `Add ${k.toLocaleString("en-US")} to unsaved changes`,
  addAndRun: (k: number) => `Add ${k.toLocaleString("en-US")} and run Epoch`,
  epochMinCases: (missing: number) =>
    `An Epoch needs at least 3 failing cases. Add ${missing} more to run one.`,
  tickOne: "Tick at least one draft.",
  waitDrafting: "Wait for drafting to finish, or stop it, then Run Epoch.",
  noEpoch: "Your plan doesn't include Epoch.",
  // Run Epoch confirm
  epochTitle: (k: number) => `Run Epoch on ${plural(k, "scenario")}`,
  epochBody:
    "Run Epoch adds the kept ones to the environment's scenarios and runs them on the current version first.",
  epochDiscard:
    "Every other case of this import is discarded, including ones not drafted yet.",
  runEpoch: "Run Epoch",
  epochError: "Couldn't start Run Epoch.",
  epochStarted: (k: number) =>
    `Running the ${plural(k, "scenario")} on the current version first. The Epoch starts when that run finishes.`,
  viewRun: "View run",
  // The review's Epoch block, [ours]
  epochMeasuring:
    "Running the kept scenarios on the current version. The Epoch starts when that run finishes.",
  epochLaunched: "The Epoch is running on the kept scenarios.",
  epochEnded: "The Epoch ended before it started.",
  viewEpoch: "View Epoch ↗",
  viewBaseline: "View baseline run ↗",
  rejected: "Draft rejected",
  merged: (k: number) => `${k} drafts merged into one`,
};

export const ERROR_FEED_COPY = {
  title: "From an Error Feed issue",
  subtitle: (project: string) =>
    `Observe project ${project} · pick issues or situations — personal data is replaced before anything is saved`,
  search: "Search issues by id or title…",
  anySeverity: "Any severity",
  unavailableTitle: "Error Feed is not enabled on this plan",
  unavailableBody:
    "Upgrade your plan to turn Error Feed issues into scenarios, or add scenarios from production traffic, failing cases, or a dataset.",
  emptyTitle: "No open issues from this agent",
  emptyBody: (project: string) =>
    `Nothing open in ${project} right now. New issues from this project show up here.`,
  noMatch: "No issues match your filters.",
  loadError: "Couldn't load Error Feed issues.",
  timeoutDetail: "The request timed out. Try again.",
  situationsError: "Couldn't load this issue's situations.",
  reproduceNote:
    "Picked situations are drafted as regression scenarios and can be checked 3 times on today's agent before you add them. Names, numbers, emails and addresses are redacted before anything is saved.",
  continueWith: (n: number) =>
    n ? `Continue with ${plural(n, "situation")}` : "Pick situations",
  openInFeed: (clusterId: string) => `Open ${clusterId} in Error Feed ↗`,
  selectAll: "Select all",
  clear: "Clear",
};

export const FAILING_CASES_COPY = {
  title: "From failing cases",
  subtitle:
    "Pick failed or flaky scenarios from a completed run to generate targeted variations.",
  search: "Search by scenario or failed check…",
  noRunsTitle: "No completed runs yet",
  noRunsBody:
    "Failing cases come from this environment's runs. Run the suite first — anything that fails or comes out flaky shows up here.",
  noFailuresTitle: "Nothing failed in this run",
  noFailuresBody:
    "Every evaluated scenario passed in this run. Pick an earlier run or add scenarios from another source.",
  noMatch: "No failing cases match your search.",
  loadError: "Couldn't load failing cases.",
  timeoutDetail: "The request timed out. Try again.",
  loadingCases: "Loading failing cases…",
  variationNote:
    "Each failing case becomes targeted variations with a different caller, wording and starting records, keeping the same goal and checks. You can check each variation on today's agent (1 trial each) before adding.",
  continueWith: (n: number) =>
    n ? `Continue with ${plural(n, "failing case")}` : "Pick failing cases",
  openRun: (runNumber: number) => `Open Run #${runNumber} ↗`,
  selectAll: "Select all",
  clear: "Clear",
};

export const isRequestTimeout = (error: unknown) => {
  if (!error || typeof error !== "object") return false;
  const err = error as { transportCode?: string; code?: string };
  return err.transportCode === "ECONNABORTED" || err.code === "ECONNABORTED";
};
