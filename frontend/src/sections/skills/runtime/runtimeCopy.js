// Stream A copy (SKILL-TRACES §2.1 and §2.2, UX-06). Every runtime component,
// including the Observe ones in lane ST9, imports its words from here. A load
// is never "use": this module never says "Used", "using" or "in use", and it
// never says "Error rate", "In scope" or "unrecognised digest".

const formatter = new Intl.NumberFormat("en-US");

export const plural = (count, one, many = `${one}s`) =>
  `${formatter.format(count)} ${count === 1 ? one : many}`;
export const formatCount = (value) =>
  value === null || value === undefined ? "—" : formatter.format(value);
export const formatPercent = (rate) => {
  if (rate === null || rate === undefined || !Number.isFinite(Number(rate))) return "—";
  const value = Number(rate) * 100;
  const rounded = value >= 10 ? Math.round(value) : Math.round(value * 10) / 10;
  return `${rounded}%`;
};
export const formatMs = (ms) => {
  if (ms === null || ms === undefined || !Number.isFinite(Number(ms))) return "—";
  const value = Number(ms);
  return value >= 1000 ? `${(value / 1000).toFixed(value >= 10000 ? 0 : 1)} s` : `${Math.round(value)} ms`;
};
export const formatCost = (value) => {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "—";
  const number = Number(value);
  if (number === 0) return "$0";
  return number < 0.01 ? `$${number.toPrecision(2)}` : `$${number.toFixed(number < 1 ? 3 : 2)}`;
};
export const versionName = (version) => (version === null || version === undefined ? "Unknown version" : `v${version}`);

// §2.2 surface names.
export const RUNTIME_TAB = "Runtime";
export const LOADED_BY = "Loaded by";
export const SKILLS_LOADED = "Skills loaded";
export const SKILLS_LOADED_AT_RUNTIME = "Skills loaded at runtime";
export const LINKED_NO_LOADS = "Linked, no loads recorded";
export const LOADED_7_DAYS = "Loaded (7 days)";
export const LINKED_CONTEXTS = "Linked contexts";
export const ACTIVITY_TAB = "Activity";
export const RETRIEVAL_FETCHES = "Retrieval (fetches)";

// §2.1 facts.
export const FETCHED = "Fetched";
export const LINKED = "Linked";
export const LOADED = "Loaded";
export const LOAD_FAILED = "Load failed";
export const NO_LOADS_RECORDED = "No loads recorded";
export const RAN_AFTER_LOADING = "Ran after loading";
export const FAILED_REQUESTS = "Failed requests";
export const CONTENTS_MISMATCH = "Contents don't match the published version";
export const EVIDENCE = Object.freeze({
  delivered: "Given to the app",
  agent_read: "Read by the agent",
  declared: "Reported by the app",
});
export const askedFor = (selector) => `Asked for ${selector}`;
export const askedForVersion = (version) => `Asked for v${version}`;
export const labelNow = (label) => `${label} now`;
export const NOT_LINKED_HERE = "not linked here";
export const LINKED_BADGE = "linked";

// Metric names.
export const METRIC = Object.freeze({
  agent: "Agent",
  skill: "Skill",
  version: "Version",
  traces: "Traces",
  agents: "Agents",
  failedRequests: FAILED_REQUESTS,
  p95: "p95",
  p50: "p50",
  costPerTrace: "Cost per trace",
  tokens: "Tokens per trace",
  loadTime: "Load time",
  cachedShare: "Cached",
  costAfterLoading: "Cost after loading",
  askedFor: "Asked for",
  lastLoaded: "Last loaded",
});
const METRIC_PHRASE = { failed_requests: "failed requests", latency_p95: "p95 latency", traces: "traces", cost_per_trace: "cost per trace" };
/** "failed requests", "p95 latency", "<eval> pass rate". */
export const metricPhrase = (metric, evalName) => {
  if (typeof metric === "string" && metric.startsWith("eval:")) return `${evalName || "eval"} pass rate`;
  return METRIC_PHRASE[metric] || String(metric || "").replace(/_/g, " ");
};
/** Which way "worse" goes for a metric: rates and latency rise, pass rates fall. */
export const worseDirection = (metric) => (typeof metric === "string" && metric.startsWith("eval:") ? "down" : "up");

// Window controls.
export const WINDOW_OPTIONS = Object.freeze([
  { value: "24h", label: "24 hours", hours: 24 },
  { value: "7d", label: "7 days", hours: 24 * 7 },
  { value: "30d", label: "30 days", hours: 24 * 30 },
]);
export const DEFAULT_WINDOW = "7d";
export const WINDOW_LABEL = "Window";
export const PROJECTS_LABEL = "Projects";
export const COLUMNS_LABEL = "Columns";
export const windowPhrase = (value) => {
  const option = WINDOW_OPTIONS.find((item) => item.value === value);
  return option ? `the last ${option.label}` : "this window";
};

// Lead sentence (§7.3 item 3).
export const leadSentence = ({ subject, agents, projects, compare }) => {
  if (!agents) return null;
  const first = `${subject} is loaded by ${plural(agents, "agent")} in ${plural(projects || 1, "project")}.`;
  if (!compare || !compare.agents) return first;
  return `${first} On the ${plural(compare.agents, "agent")} that loaded both versions, ${metricPhrase(compare.metric)} ${compare.metric === "failed_requests" ? "are" : "is"} ${compare.aText} on v${compare.versionA} and ${compare.bText} on v${compare.versionB}.`;
};

// Failed loads and contents (§7.3 items 1 and 2, UX-04).
const ERROR_TYPE = {
  integrity: "integrity",
  authorization: "authorization",
  lease: "lease",
  not_found: "not found",
  local_modification: "changed on disk",
  other: "other",
};
// Display maps are keyed by values a producer reports, so read own keys only:
// a reported "constructor" or "toString" must not pick up an Object member.
export const ownName = (map, key, fallback = key) =>
  typeof key === "string" && Object.hasOwn(map, key) ? map[key] : fallback;
export const errorTypeName = (type) => ownName(ERROR_TYPE, type, ERROR_TYPE.other);
export const ERROR_TYPE_DETAIL = Object.freeze({
  integrity: "integrity check",
  authorization: "not authorized",
  lease: "lease expired",
  not_found: "not found",
  local_modification: "changed on disk",
  other: "other error",
});
// SKILL-LOAD-EMITTER §1.4: display names for the host `fi.skill.load.via`
// values. Any other via value is shown as reported.
export const VIA_NAMES = Object.freeze({ "host.claude-code": "Claude Code", "host.codex": "Codex" });
export const viaName = (via) => ownName(VIA_NAMES, via, via);
export const failedLoadsSentence = ({ total, name, windowValue, byErrorType = {} }) => {
  const parts = Object.entries(byErrorType)
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1])
    .map(([type, count]) => `${formatCount(count)} ${errorTypeName(type)}`);
  return `${plural(total, "load")} of ${name} failed in ${windowPhrase(windowValue)}${parts.length ? ` (${parts.join(", ")})` : ""}.`;
};
export const MATCHED_BY_NAME = "Matched by the name the app reported.";
export const mismatchSentence = (loads) =>
  `${plural(loads, "load")} had contents that don't match the published version. They're left out of the numbers below.`;
export const OPEN_THOSE_TRACES = "Open those traces";
export const failedLoadChip = (name, errorType) =>
  `${name} · load failed${errorType ? ` · ${ownName(ERROR_TYPE_DETAIL, errorType, ERROR_TYPE_DETAIL.other)}` : ""}`;

// Loaded by table (§7.3).
export const versionsWithNoLoads = (count) => `${plural(count, "version")} with no loads recorded`;
export const OPEN_SKILL_VERSION = "Open skill version";
export const COPY_LINK = "Copy link";
export const LINK_COPIED = "Link copied";
export const COPY_FAILED = "Couldn't copy the link.";
export const unnamedAgent = (project) => `Unnamed agent in ${project || "this project"}`;
export const NAME_IT = "Name it";
export const NAME_IT_LEAD = "Give this agent a name so its loads get their own row. One line does it:";
export const NAME_IT_SNIPPETS = Object.freeze([
  { label: "Python", code: 'with agent_scope(agent="refund-agent"):\n    ...' },
  { label: "Any language", code: "OTEL_SERVICE_NAME=refund-agent" },
]);
export const CONNECTED_APP_BADGE = "Connected app";
export const lowSampleCount = (count, total) => `${formatCount(count)} of ${formatCount(total)}`;
export const lowSampleTitle = (traces) => `Low sample: ${plural(traces, "trace")}. No change is shown below 30 traces.`;
export const evalCell = (mean, coverage) =>
  `${mean === null || mean === undefined ? "—" : Number(mean).toFixed(2)} · ${formatPercent(coverage)} evaluated`;
export const askedForMix = (requestedLabels = {}, requestedVersions = {}) => {
  const entries = [
    ...Object.entries(requestedLabels).map(([label, count]) => [`asked for ${label}`, count]),
    ...Object.entries(requestedVersions).map(([version, count]) => [`asked for v${version}`, count]),
  ];
  const total = entries.reduce((sum, [, count]) => sum + count, 0);
  if (!total) return "—";
  const text = entries
    .sort((a, b) => b[1] - a[1])
    .map(([phrase, count]) => `${phrase} ${formatPercent(count / total)}`)
    .join(" · ");
  return text.charAt(0).toUpperCase() + text.slice(1);
};
export const projectLine = ({ projectName, traces, failedRequests }) =>
  `${projectName} · ${plural(traces ?? 0, "trace")}${failedRequests === null || failedRequests === undefined ? "" : ` · ${formatCount(typeof failedRequests === "object" ? failedRequests.count : failedRequests)} failed`}`;
export const CHOOSE_PROJECT = (what) => `Choose a project for ${what}`;
export const VIEWING_ROW = "Viewing";
export const PRODUCTION_ROW = "production now";

// Files read: per-file load evidence for one version. File names come from the
// published version only; anything else the app reported is shown as a count.
export const FILES_READ = "Files read";
export const FILES_READ_COPY = Object.freeze({
  file: "File",
  loads: "Loads",
  lead: (version) => `Files of ${versionName(version)} read by agents, by published file name.`,
  // A read of a file that is not part of the published version has no name.
  unmanaged: (count) => `${plural(count, "read")} of unmanaged files (outside the published version)`,
  // An app lists a capped number of files per load and only counts the rest.
  dropped: (count) => `${plural(count, "read")} counted but not listed by the app`,
  unmatched: (count) => `${plural(count, "read")} didn't match the published files`,
  malformed: (count) => `${plural(count, "load")} reported files in a form that couldn't be read`,
  more: "Showing the files read in the most traces.",
  loading: "Loading files read",
  error: "Couldn't load the files read.",
});

// About this data (§7.3 item 7).
export const ABOUT_THIS_DATA = "About this data";
export const ABOUT_LINES = Object.freeze([
  "A trace can load several skills and versions, so these groups overlap. Numbers are never added across rows.",
  "Comparisons show what happened after a change, not what caused it.",
  "A load is recorded on the first read of any file of a skill version inside a trace.",
  "A failed request is a trace whose root span ended with an error.",
  "“Only this skill” counts traces where no other skill load was recorded in the trace.",
]);

// Move state (§7.3 header, UX-01).
export const hoursLeft = (hours) => `${Math.max(0, Math.ceil(hours))} h left`;
export const moveChipText = ({ verdict, toVersion, metric, evalName, agents, hoursElapsed, hoursTotal, hoursRemaining }) => {
  const version = `v${toVersion}`;
  if (verdict === "watching") return `Watching ${version} · ${hoursLeft(hoursRemaining)}`;
  const phrase = metric ? `${metricPhrase(metric, evalName)} ${worseDirection(metric)}` : "worse";
  if (verdict === "worse_so_far") {
    return `${version}: ${phrase} so far · ${plural(agents, "agent")} crossed the threshold · ${Math.floor(hoursElapsed)} of ${Math.round(hoursTotal)} h`;
  }
  if (verdict === "worse") return `${version}: ${phrase} · ${plural(agents, "agent")} crossed the threshold`;
  return null;
};
export const libraryMoveText = ({ verdict, toVersion, metric, evalName }) => {
  if (verdict === "watching") return `v${toVersion} · watching`;
  if (verdict === "worse_so_far" || verdict === "worse") {
    return metric ? `v${toVersion} · ${metricPhrase(metric, evalName)} ${worseDirection(metric)}` : `v${toVersion} · worse after the move`;
  }
  return null;
};

// Move card (§7.3, UX-05).
export const moveTitle = ({ label = "production", fromVersion, toVersion, windowHours }) =>
  `${label.charAt(0).toUpperCase()}${label.slice(1)} moved from ${fromVersion == null ? "no version" : `v${fromVersion}`} to v${toVersion} · ${plural(windowHours, "hour")} each side`;
export const contextReleaseTitle = ({ fromVersion, toVersion, windowHours }) =>
  `Released v${toVersion} (was ${fromVersion == null ? "unreleased" : `v${fromVersion}`}) · ${plural(windowHours, "hour")} each side`;
export const beforeCut = ({ toVersion, date }) => `The before period starts at the earlier move to v${toVersion} on ${date}.`;
export const collecting = ({ hoursElapsed, hoursTotal, traces }) =>
  `Collecting: ${Math.floor(hoursElapsed)} of ${Math.round(hoursTotal)} hours, ${plural(traces ?? 0, "trace")} so far`;
export const soFar = ({ hoursElapsed, hoursTotal }) => `so far · ${Math.floor(hoursElapsed)} of ${Math.round(hoursTotal)} h`;
export const SAME_AGENTS = "Same agents before and after";
// Same-agent rows count only loads of the moved-to version.
const movedTo = (toVersion) => (toVersion == null ? "the new version" : `v${toVersion}`);
export const sameAgentsLead = ({ agents, toVersion }) =>
  `${plural(agents, "agent")} that loaded ${movedTo(toVersion)} after the move and were active before. After counts only ${movedTo(toVersion)} loads.`;
// A completed move with too few loads of the moved-to version.
export const notEnoughDataText = (toVersion) =>
  `${movedTo(toVersion)} was loaded too few times after the move to judge it`.replace(/^the/, "The");
// The verdict needs one agent with MIN_TRACES on each side (runtime_usage.MIN_TRACES).
export const MIN_TRACES = 30;
const pooledTraces = (move, side) => {
  const item = (move?.allAgents?.metrics || []).find((row) => Number.isFinite(row?.[`${side}Traces`]));
  return item ? item[`${side}Traces`] : null;
};
/**
 * Why a completed move could not be judged, read from fields the comparison
 * already returns. A side whose pooled all-agent trace count is below the
 * minimum is below it for every agent, so only then is that side named.
 */
export const notEnoughDataReason = (move) => {
  if (move?.eventId && move.toVersion == null) return "no_moved_to_version";
  if (move?.eventId && move.fromVersion == null) return "no_earlier_version";
  const before = pooledTraces(move, "before");
  const after = pooledTraces(move, "after");
  if (before === null || after === null) return "unknown";
  if (before < MIN_TRACES && after < MIN_TRACES) return "too_few_both";
  if (after < MIN_TRACES) return "too_few_moved_to";
  if (before < MIN_TRACES) return "too_few_before";
  // Both pooled sides are full: the loads are split across agents, or traces
  // lack root spans. Name no side.
  return "no_eligible_agent";
};
const movedFrom = (fromVersion) => (fromVersion == null ? "the earlier version" : `v${fromVersion}`);
const capitalize = (text) => text.replace(/^the/, "The");
export const NOT_ENOUGH_DATA_TEXT = Object.freeze({
  no_moved_to_version: () => "This move has no new version to judge",
  no_earlier_version: ({ toVersion }) => `There was no version before ${movedTo(toVersion)} to compare with`,
  too_few_both: () => "Too few loads before and after the move to judge it",
  too_few_moved_to: ({ toVersion }) => notEnoughDataText(toVersion),
  too_few_before: ({ fromVersion }) => capitalize(`${movedFrom(fromVersion)} was loaded too few times before the move to compare`),
  no_eligible_agent: () => VERDICT_TEXT.not_enough_data,
  unknown: () => VERDICT_TEXT.not_enough_data,
});
/** `move` is the comparison response; only not_enough_data reads it. */
export const verdictText = (verdict, move) =>
  verdict === "not_enough_data"
    ? NOT_ENOUGH_DATA_TEXT[notEnoughDataReason(move)]({ fromVersion: move?.fromVersion, toVersion: move?.toVersion })
    : VERDICT_TEXT[verdict] || null;
export const SAME_AGENTS_NO_MOVED_TO_VERSION = "This move has no new version, so there is no same-agent comparison.";
export const sameAgentsEmpty = (toVersion) =>
  `No agent active before the move has loaded ${movedTo(toVersion)} yet. There is no same-agent comparison yet.`;
export const controlLine = ({ version, agents }) => `v${version} in the same period, ${plural(agents, "agent")}`;
export const ALL_AGENTS = "All agents";
export const BY_AGENT = "By agent";
export const ADOPTION = "Who moved";
export const BEFORE = "Before";
export const AFTER = "After";
export const reviewFailed = (count) => `Review ${plural(count, "failed request")}`;
export const rollBackTo = (version) => `Roll back to v${version}`;
const labelTitle = (label) => {
  const text = String(label || "production");
  return `${text.charAt(0).toUpperCase()}${text.slice(1)}`;
};
export const requestRollbackTo = (version) => `Request rollback to v${version}`;
export const ROLLBACK_TITLE = "Roll back this move";
export const ROLLBACK_LOADING = "Loading the rollback";
export const ROLLBACK_PREVIEW_ERROR = "Couldn't load this rollback.";
export const ROLLBACK_STALE = "This label changed since you opened this. Reload to review where it points now.";
export const ROLLBACK_RELOAD = "Reload";
export const ROLLBACK_NOW = "Now";
export const ROLLBACK_AFTER = "After rollback";
export const ROLLBACK_NOTE_LABEL = "Note (optional)";
export const ROLLBACK_REVIEWER_LABEL = "Reviewer";
export const ROLLBACK_OPEN_REQUEST = "Open request";
export const ROLLBACK_CHANGED = "This rollback changed since you reviewed it. Review the new version before sending it.";
export const ROLLBACK_CHANGED_CHECK_FIRST = "This rollback changed since you reviewed it. Check the status of your last send first.";
export const ROLLBACK_REVIEW_AGAIN = "Review changes";
export const ROLLBACK_NOT_APPLIED = "The label didn't move. You can roll it back again.";
export const ROLLBACK_AGAIN = "Roll back again";
export const ROLLBACK_REQUEST_NOT_FOUND =
  "No request for this rollback was found. Sending it again can't create a second request.";
export const ROLLBACK_SEND_AGAIN = "Send again";
export const ROLLBACK_CHECK_FAILED = "Couldn't check the status. Nothing was sent again.";
export const ROLLBACK_CHECK_STATUS = "Check status";
export const rollbackSummary = ({ label, fromVersion, toVersion }) =>
  `${labelTitle(label)} points to v${fromVersion}. Rolling back points it to v${toVersion} again.`;
export const rollbackProtectedNote = (label) =>
  `${labelTitle(label)} is protected. This sends a rollback request: ${label} moves only after another reviewer approves it and an admin releases it.`;
export const rolledBack = ({ label, version }) => `${labelTitle(label)} now points to v${version}.`;
export const rollbackRequested = (reviewer) =>
  `Rollback requested${reviewer ? ` from ${reviewer}` : ""}. Nothing moves until it is approved and released.`;
export const ROLLBACK_REASON = Object.freeze({
  permission_denied: "You can't move this label with your current access.",
  principal_not_supported: "A rollback request needs a person or a user key, not a system key.",
  access_revoked: "You can't move this label with your current access.",
});
export const rollbackReason = (reason) =>
  ROLLBACK_REASON[reason] || "This version can't be released right now.";
// The outcome the scheduled check recorded for a move, beside the live verdict.
export const CONSEQUENCE_TEXT = Object.freeze({
  regressed: "Recorded: worse after the move",
  held: "Recorded: held after the move",
  insufficient_evidence: "Recorded: not enough traces to judge the move",
});
export const consequenceText = (consequence) => {
  const text = consequence ? CONSEQUENCE_TEXT[consequence.outcome] : null;
  if (!text) return null;
  return consequence.outcome === "regressed" && consequence.windowComplete === false
    ? `${text}, before its window closed`
    : text;
};
// A live comparison reads a capped number of projects. A verdict other than
// worse then speaks for the projects read, never for the whole workspace. A
// recorded held or not-enough-traces outcome read every project first.
export const partialVerdict = (text) => `${text} in the projects read`;
export const PARTIAL_SCOPE =
  "This live view read only some of this workspace's projects. Choose projects to read the rest.";
export const recordedForAllProjects = (text) => `${text} (all projects)`;
export const VERDICT_TEXT = Object.freeze({
  watching: "Watching",
  worse_so_far: "Worse so far after the move",
  worse: "Worse after the move",
  better: "Better after the move",
  no_change: "No change after the move",
  not_enough_data: "Not enough traces to compare",
});
export const notMovedText = ({ reason, fromVersion, toVersion, contextName, cached }) => {
  switch (reason) {
    case "got_new":
      return `Got v${toVersion}`;
    case "asked_for_version":
      return `Still on v${fromVersion}: the app asks for v${fromVersion}`;
    case "pinned_in_context":
      return `Still on v${fromVersion}: pinned in ${contextName || "its agent context"}`;
    case "waiting_for_context_release":
      return `Still on v${fromVersion}: waiting for a ${contextName || "context"} release`;
    case "got_old_after_move":
      return `Got v${fromVersion} after the move${cached ? ", from a cached copy" : ""}`;
    case "not_seen":
    default:
      return "Not seen after this move";
  }
};
export const OPEN_CONTEXT = "Open context";
export const deltaText = (delta, metric) => {
  if (delta === null || delta === undefined || !Number.isFinite(Number(delta))) return null;
  const value = Number(delta);
  if (value === 0) return "no change";
  const arrow = value > 0 ? "↑" : "↓";
  if (metric === "failed_requests" || (typeof metric === "string" && metric.startsWith("eval:"))) {
    return `${arrow} ${Math.abs(value * 100).toFixed(1)} pts`;
  }
  return `${arrow} ${Math.abs(value * 100).toFixed(0)}%`;
};
export const changedSkillLine = ({ name, fromVersion, toVersion, change }) => {
  if (change === "added") return `${name}: added at v${toVersion}`;
  if (change === "removed") return `${name}: removed (was v${fromVersion})`;
  return `${name}: v${fromVersion} → v${toVersion}`;
};
export const CHANGED_SKILLS = "Skills that changed in this release";
export const SERIES_TITLE = (metric) => `${metricPhrase(metric).replace(/^./, (c) => c.toUpperCase())} by version`;
export const MOVE_MARKER = "Move";

// Other skills in the same-agent traces of a skill move. Context beside the
// verdict, never a reason for it: every line says what was loaded alongside.
export const ATTRIBUTION_TITLE = "Other skills in these traces";
export const ATTRIBUTION_UNAVAILABLE = "Other skills in these traces can't be shown for this move right now.";
const attributionSide = (side) =>
  `${formatCount(side?.multiSkillTraces ?? 0)} of ${plural(side?.traces ?? 0, "trace")}`;
export const attributionCounts = ({ before, after }) =>
  `Also loaded another skill: ${attributionSide(before)} before, ${attributionSide(after)} after`;
export const attributionUnrecognized = ({ before, after }) =>
  `Traces with a skill that can't be named here: ${formatCount(before ?? 0)} before, ${formatCount(after ?? 0)} after`;
export const CO_LOADED = "Skills also loaded in these traces";
export const CO_LOADED_CHANGED = "Version changed";
const coLoadedVersions = (versions) => (versions?.length ? versions.map(versionName).join(", ") : "none");
export const coLoadedLine = ({ beforeVersions, afterVersions, beforeTraces, afterTraces }) =>
  `${coLoadedVersions(beforeVersions)} before, ${coLoadedVersions(afterVersions)} after · ${plural(beforeTraces ?? 0, "trace")} before, ${plural(afterTraces ?? 0, "trace")} after`;
export const ONLY_THIS_SKILL = "Only this skill";
// The table pools every such trace from the same agents; the agent count is
// only those with such traces on both sides, so it is its own sentence.
export const ONLY_THIS_SKILL_LEAD = "Traces from the same agents with no other skill load recorded.";
export const onlyThisSkillAgents = (agents) =>
  `${plural(agents, "agent")} ${agents === 1 ? "has" : "have"} such traces on both sides.`;
export const ONLY_THIS_SKILL_EMPTY = "No agent has traces with no other skill load on both sides of this move.";

// Receipt (§7.3 "Links into the card").
export const receiptLoads = ({ agents, verdictText }) =>
  `Loaded by ${plural(agents, "agent")} since the move${verdictText ? ` · ${verdictText}` : ""}`;
export const HOW_IT_WENT = "How it went";

// Diagnosis (§7.6, UX-07).
export const DIAGNOSIS = Object.freeze({
  noTracingProject: "Loads are recorded in traces. This workspace has no tracing project yet.",
  neverFetched: (kind) => `Nobody has fetched this ${kind} yet.`,
  notFetchedInWindow: ({ kind, windowValue }) => `Nobody fetched this ${kind} in ${windowPhrase(windowValue)}.`,
  olderSdk: ({ count, kind, windowValue, minVersion }) =>
    `${plural(count, "consumer")} fetched this ${kind} in ${windowPhrase(windowValue)}. None can record loads: they use an SDK older than ${minVersion || "the first version that records loads"}.`,
  tracingUnavailable: ({ count, kind, windowValue, off, noOtel }) => {
    const parts = [
      off ? `${formatCount(off)} ${off === 1 ? "has" : "have"} tracing switched off` : null,
      noOtel ? `${formatCount(noOtel)} ${noOtel === 1 ? "has" : "have"} no OpenTelemetry set up` : null,
    ].filter(Boolean);
    return `${plural(count, "consumer")} fetched this ${kind} in ${windowPhrase(windowValue)}. ${parts.join(", ")}.`.replace(/^./, (c) => c.toUpperCase());
  },
  nonSdk: ({ fetches, channels }) =>
    `Fetched ${fetches ? `${plural(fetches, "time")} ` : ""}through ${channels}. Loads are recorded only from the Python or TypeScript SDK.`,
  awaiting: "Consumers can record loads, but none arrived in this window.",
  partial: ({ agents, others, kind }) =>
    `${agents > 0 ? `Loads recorded from ${plural(agents, "agent")}` : "Some consumers can record loads"}. ${plural(others, "other consumer")} fetched this ${kind} and can't record loads.`,
  noReadableProjects: (kind) => `You can't open the projects where this ${kind} is loaded. Ask a workspace admin for access.`,
  unknown: "Loads haven't been recorded here yet, and the reason couldn't be worked out from the fetches.",
  linkedNotRead: "Other skills in this context recorded loads in this window. No app read this one.",
  lowSample: "Rows with fewer than 30 traces show their counts in grey, with no change.",
  noEvals: "No evals ran on these traces.",
  rootMissing: (count) => `${plural(count, "trace")} ${count === 1 ? "has" : "have"} no root span yet and ${count === 1 ? "isn't" : "aren't"} counted.`,
  projectCap: ({ shown, total }) => total
    ? `Showing ${formatCount(shown)} of ${formatCount(total)} projects.`
    : `Showing the first ${formatCount(shown)} projects. Choose projects above to see the others.`,
  unreadable: (count) => `${plural(count, "project")} you can't open ${count === 1 ? "isn't" : "aren't"} included.`,
  readBudget: "This took too long. Try a shorter window.",
});
export const DIAGNOSIS_ACTIONS = Object.freeze({
  setUpTracing: "Set up tracing",
  install: "Install",
  upgrade: "Upgrade steps",
  fixTracing: "How to turn it on",
  docs: "Docs",
  checkTracing: "Check tracing",
  seeWhich: "See which",
  chooseProjects: "Choose projects",
  retry: "Retry",
  setUpEval: "Set up an eval",
});
export const TRACING_FIX = Object.freeze({
  off: "Remove FI_SKILLS_TRACING=off from the app's environment.",
  no_otel: "Call traceAI register() (or set up any OpenTelemetry tracer provider) before the app reads skills.",
  load_only: "Tracing records loads only. Call agent_scope() to stamp every span.",
});
export const CHANNEL_NAMES = Object.freeze({ api: "API", mcp: "MCP", download: "download", sdk: "SDK" });
export const consumerLine = ({ label, channel, sdkVersion, tracingMode }) =>
  [label || "Unnamed consumer", ownName(CHANNEL_NAMES, channel, channel), sdkVersion ? `SDK ${sdkVersion}` : null, tracingMode ? `tracing ${tracingMode.replace("_", " ")}` : null]
    .filter(Boolean)
    .join(" · ");
export const TRACE_SKILLS_DOCS = "https://docs.futureagi.com/docs/skills/trace-skills";

// States (§7.7, UX-15).
export const RUNTIME_ERROR = "Could not load runtime data. Your skill and versions are unchanged.";
export const CONTEXT_RUNTIME_ERROR = "Could not load runtime data. Your agent context and versions are unchanged.";
export const RUNTIME_UNAVAILABLE = "Runtime data is temporarily unavailable.";
export const LOADING_RUNTIME = "Loading runtime data";
export const CANT_OPEN_PROJECT = "You can't open this project.";
export const COULDNT_LOAD = "Couldn't load";
export const CANT_RECORD_YET = "Can't record loads yet";
export const MOVE_CARD_ERROR = "Couldn't load this move.";

// Check tracing (§7.3 Install, UX-14).
export const CHECK_TRACING = "Check tracing";
export const CHECK_AGAIN = "Check again";
export const STOP_WAITING = "Stop waiting";
export const waitingFor = (elapsed) => `Waiting for the next load… ${elapsed}`;
export const received = ({ name, version, agent, ago }) =>
  `Received ${name} v${version}${agent ? ` from ${agent}` : ""} ${ago}`;
export const NO_LOAD_IN_10 = "No load arrived in 10 minutes";
export const lastFetchReason = ({ sdkVersion, language, tracingMode, minVersion }) => {
  if (tracingMode === "off") return `The last fetch came from ${language || "an SDK"} with tracing switched off. ${TRACING_FIX.off}`;
  if (tracingMode === "no_otel") return `The last fetch came from ${language || "an SDK"} with no OpenTelemetry set up. ${TRACING_FIX.no_otel}`;
  if (sdkVersion) {
    return `The last fetch came from ${language ? `${language} ` : ""}${sdkVersion}, which can't record loads. Upgrade to ${minVersion || "the latest version"} or later.`;
  }
  return null;
};
export const CHECK_TRACING_VIEWER = "Only people who can install can check tracing.";
export const CHECK_TRACING_LEAD = "Run your app once, then check that its load arrives here.";

// Agent panel (§7.5, UX-10).
export const AGENT_PANEL_TITLE = "Agent";
export const CLOSE_AGENT_PANEL = "Close agent panel";
export const SERVICE = "Service";
export const PROJECT = "Project";
export const CONTEXT = "Agent context";
export const agentLoadedLead = (count) => `${plural(count, "skill version")} loaded in this window`;

// Linked skills column and footer (§7.4, UX-09).
export const tracesCount = (count) => plural(count, "trace");
export const loadedAsOther = ({ loaded, linked }) =>
  `Loaded as ${loaded.map((version) => `v${version}`).join(", ")}; this context links v${linked}`;
export const LOADED_NOT_LINKED = "Loaded but not linked here";

// §2.2 and §9.1: words a new component must never render.
export const FORBIDDEN_RUNTIME_WORDS = Object.freeze([
  /\bused\b/i,
  /\busing\b/i,
  /\bin use\b/i,
  /\buses\b/i,
  /error rate/i,
  /in scope/i,
  /unrecognised digest/i,
  /\bunused\b/i,
  /\b0 agents\b/i,
]);
export const forbiddenRuntimeWords = (text) =>
  FORBIDDEN_RUNTIME_WORDS.filter((pattern) => pattern.test(String(text || ""))).map(String);
