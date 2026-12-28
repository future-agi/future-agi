// Scenarios-tab copy and grouping helpers.
//
// deriveUseCase / groupScenarios are copied verbatim from the designer
// ScenariosStep (REF lines 522-571). The grouping is what both the list and the
// table read: rows are bucketed by the axis the reader chose — the task the
// agent is asked to do (Goal), the caller (Persona), or the first step
// (Sub-goal) — not by the derivation kind they fell out of.

import { ROW_HEIGHT } from "src/theme/sizes";
import { paths } from "src/routes/paths";
import { subTasksFor } from "src/api/simulate-environments/_fixtures/contract";
import { observeHref } from "../../evidence/evidence.constants";

// Table row height, as the Display menu names it: the least a row takes (as
// the trace tables do, so short texts change too), how many lines a text cell
// shows and how many sub-goals are listed. 0 lines and Infinity show all.
export const ROW_HEIGHTS = {
  Short: { height: ROW_HEIGHT.twoLine, lines: 3, subTasks: 3 },
  Medium: { height: 80, lines: 5, subTasks: 5 },
  Large: { height: 100, lines: 8, subTasks: 8 },
  "Extra large": { height: 150, lines: 0, subTasks: Infinity },
};

// Toolbar buttons are the theme's small secondary buttons; this only keeps a
// label on one line and the button from shrinking.
export const SCENARIO_TOOLBAR_COMPACT = "@container (max-width: 940px)";

export const scenarioToolbarButtonSx = { whiteSpace: "nowrap", flexShrink: 0 };

export const MAX_TAG_LENGTH = 64;

export const SCENARIO_TAGS_COPY = {
  tag: "Tag",
  tagTip: "Add or remove a tag on the selected scenarios",
  bulkTitle: (n) => `Tag ${n} scenario${n === 1 ? "" : "s"}`,
  noNewVersion: "No new version",
  undo: "Undo",
  search: "Search tags",
  add: "Add",
  remove: "Remove",
  newTag: "Type a new tag and press Enter",
  none: "No tags yet",
  unavailable: "Tags couldn't load",
  added: (tag, n) => `Added ${tag} to ${n} scenario${n === 1 ? "" : "s"}`,
  removed: (tag, n) => `Removed ${tag} from ${n} scenario${n === 1 ? "" : "s"}`,
  failed: "Couldn't change the tags. Try again",
  refused: "Those tags can't be saved",
  tooLong: `A tag can be at most ${MAX_TAG_LENGTH} characters`,
};

export const SCENARIOS_COPY = {
  searchPlaceholder: "Search scenarios…",
  addLabel: "Add scenarios",
  addShortLabel: "Add",
  editLabel: "Edit scenario",
  openRow: (name) => `Open ${name}`,
  removeLabel: "Remove from this environment",
  editNamed: (name) => `Edit ${name || "scenario"}`,
  removeNamed: (name) => `Remove ${name || "scenario"} from this environment`,
  // A composition's suite is a sealed release: each change is proved and saved as a new version.
  compositionEditHint:
    "Change these scenarios in the chat; each change is saved as a new version of the suite.",
  removeArchived: "Archived scenarios don't run. Restore it to remove it.",
  mustPassArchived: "Restore this scenario before changing must-pass.",
  deleteArchived: "Archived scenarios don't run. Restore them to delete them.",
  filterLabel: "Filter",
  filterTitle: "Filter by use case",
  clearLabel: "Clear",
  rowHeight: "Row height",
  rowHeightTableOnly: "Row height applies to Table view.",
  groupByLabel: "Group by",
  displayLabel: "Display",
  viewLabel: "View",
  hideGroup: "Hide this group",
  showAll: "Show all",
  allHidden: "Every group is hidden. Click Show all to bring them back.",
  noMatch: "No scenarios match your filters.",
  emptyTitle: "No scenarios yet",
  emptyBody:
    "Scenarios are normally derived from your agent when the environment is built.",
  critical: "Must-pass: a failure here blocks shipping",
  mustPassColumn: "Must pass",
  organise: "Organise",
  editInChat: "Edit in chat",
  briefTip: "What the caller is told to do",
  passesWhenHeldOut: "Hidden (held out)",
  batchSystem: "System",
  batchBuilt: (who) => `${who} built the environment`,
  batchChanged: (who) => `${who} changed the scenarios`,
  batchWritten: "Written from the agent",
  batchVersion: (label) => `scenarios ${label}`,
  latest: "Latest",
  allCanRun: (n) => `all ${n} can run`,
  someCanRun: (ok, n) => `${ok} of ${n} can run`,
  hideBatch: (n) => `Hide ${n}`,
  showBatch: (n) => `Show ${n}`,
};

// A scenario's state on the versions in view. Active and Validated get no mark: Active is the
// normal case and Validated only lasts until Save.
// The State filter's name for archived scenarios, which the counts line applies.
export const ARCHIVED_LABEL = "Archived";
const DRAFT_LABEL = "Not proved";

export const LIFECYCLE_COPY = {
  states: {
    draft: DRAFT_LABEL,
    kept_as_written: "Kept as written",
    archived: "Archived",
    runs_unvalidated: "Not validated here",
  },
  legacyHover:
    "Saved before checks were recorded, so nothing proved its checks can fail.",
  counts: ({
    kept_as_written: kept = 0,
    not_proved: notProved = 0,
  }) => {
    const parts = [];
    if (kept > 0) parts.push(`${kept} kept as written`);
    if (notProved > 0) parts.push(`${notProved} not proved`);
    return parts.join(" · ");
  },
  countsLegacy: (n) => ` · ${n} without a wrong-way example`,
  // Archived scenarios are left out of the list, so the count is also the way to them.
  countsArchived: (n) => `${n} archived`,
  countsArchivedHint: (on) =>
    on ? "Show all scenarios" : "Show archived scenarios",
  filterLabel: "State",
  // The list's `lifecycle` query values; archived rows show only when asked for.
  filters: [
    { value: "active", label: "Active" },
    { value: "draft", label: DRAFT_LABEL },
    { value: "kept_as_written", label: "Kept as written" },
    { value: "archived", label: ARCHIVED_LABEL },
    { value: "source_changed", label: "Source changed" },
  ],
  validate: {
    all: "Validate cases not yet proved",
    one: "Validate scenario against the environment",
    reproveAll: "Re-prove all",
    reproveAllHint:
      "Proves every scenario again in a test sandbox. It doesn't start a paid run.",
    progress: (n) => `Validating ${n} ${n === 1 ? "scenario" : "scenarios"}`,
    // The tab's one line while a validation runs.
    runningLine: (n) =>
      `Validating ${n > 0 ? `${n} ${n === 1 ? "scenario" : "scenarios"}` : "scenarios"}. Save waits until it finishes; runs use the saved version.`,
    reproveConfirmTitle: (n) =>
      n > 0 ? `Re-prove all ${n} scenarios?` : "Re-prove every scenario?",
    reproveConfirmBody:
      "Every scenario is validated again, including proved ones. Save waits until it finishes; runs use the saved version.",
    // The server's `proved` counts the scenarios the validation reached, proved or not.
    done: (reached, total) =>
      Number.isInteger(total) && total > 0
        ? `Validation finished · checked ${reached} of ${total}`
        : "Validation finished",
    noResults: "Validation finished but recorded no results. Try again.",
    elsewhere: "Another validation is running. Validate this one when it ends.",
    nothing: "Nothing to validate",
    saveWaits: "Save waits until it finishes.",
    // Why the tab's two buttons are held.
    heldHint: "A validation is running. Validate again when it finishes.",
    rowValidating: "Validating",
    rowHint: "Being proved now. Its state updates when Validate finishes.",
    failed: (reason) =>
      `Validate didn't finish${reason ? `: ${reason.replace(/\.$/, "")}` : ""}. Nothing changed; scenarios keep their state.`,
    unavailable: "Validation isn't available for this environment right now.",
    startFailed: "Couldn't start the validation. Try again.",
    tryAgain: "Try again",
  },
  archive: {
    action: "Archive",
    restore: "Restore",
    title: "Archive this scenario?",
    body: "It stops running and counting. Find it again with State: Archived, and restore it any time.",
    note: "Note (optional)",
    cancel: "Cancel",
    archived: "Archived. It no longer runs.",
    restoredLive: "Restored. It runs again.",
    restoredHeld: "Restored, but held back. Its Status says why.",
    restoredDraft: "Restored into the unsaved changes. Save to run it.",
    archiveFailed: "Couldn't archive it. Try again.",
    restoreFailed: "Couldn't restore it. Try again.",
    errors: {
      scenario_unsaved:
        "This scenario only exists in the unsaved changes. Remove it instead.",
      scenario_files_missing:
        "Its files are no longer in this version. Ask the builder chat to bring it back.",
    },
  },
  sourceChanged: {
    label: "Source changed",
    line: (version) =>
      `A rule or file it cites changed in environment v${version}.`,
    compare: "Compare",
    title: (from, to) =>
      from && to
        ? `What changed between environment v${from} and v${to}`
        : "What changed",
    rule: "Rule",
    before: (version) => `Before (v${version})`,
    after: (version) => `After (v${version})`,
    missing: "Not in this version.",
    loading: "Reading both versions…",
    failed: "Couldn't read the change. Try again.",
    validate: (n) => `Validate ${n} ${n === 1 ? "scenario" : "scenarios"}`,
    citedBy: (n, keys) =>
      `Cited by ${n === 1 ? "1 scenario" : `${n} scenarios`}: ${keys.join(", ")}`,
    showMore: (n) => `Show ${n} more`,
    hide: "Hide",
    truncated: "Only the first changes are shown.",
  },
  sourcesLabel: "Sources",
  citation: {
    confirmed: "Confirmed",
    changed: "Changed since",
    unconfirmed: "Couldn't be confirmed",
  },
  keptRuns: "Runs, but not proved.",
  notMeasured: "Not measured at run time",
  statusTitle: "Status",
  stateLabel: "State",
  notMeasuredLabel: "Not measured",
  proofLabel: "Proof",
  activeLabel: "Active",
  validatedLabel: "Validated, saves with the unsaved changes",
  proved: "Proved on these versions",
  notProved: "Not proved on these versions",
  wrongWay: {
    hint: "A deliberately wrong answer is run. The scenario only counts if its checks fail it.",
    title: "Wrong-way examples",
    caught: "Caught",
    not_caught: "Not caught",
    not_run: "Not run",
    none: "None yet.",
    noneLegacy: "None yet. Saved before proofs existed.",
  },
};

// A row the unsaved changes add or change; an added one can't be picked for a
// run yet.
export const hasUnsavedChange = (row) =>
  row?.draftChange === "added" || row?.draftChange === "changed";
export const isArchived = (row) => row?.lifecycle?.state === "archived";
// Removing an archived scenario would wait in the unsaved changes while Restore says it runs again.
export const removeTitle = (row) =>
  isArchived(row) ? SCENARIOS_COPY.removeArchived : SCENARIOS_COPY.removeLabel;
export const isUnsavedAddition = (row) => row?.draftChange === "added";
// The ids a header checkbox selects: every row but the unsaved additions.
export const selectableRowIds = (rows) =>
  rows
    .filter((r) => !isUnsavedAddition(r))
    .map((r) => r.id)
    .filter(Boolean);
// The id of an added row's visible "Save to run" reason, for its checkbox.
export const unsavedReasonId = (row) => `unsaved-${row.id}`;
// An added row's checkbox: off, and described by its "Save to run" reason.
export const unsavedCheckboxProps = (row) =>
  isUnsavedAddition(row)
    ? {
        disabled: true,
        inputProps: { "aria-describedby": unsavedReasonId(row) },
      }
    : {};

export const SCENARIO_SOURCE_CHIP = {
  authoring: "Derived",
  derived: "Derived",
  extend: "Extended",
  chat: "Chat",
  manual: "By hand",
  nudge: "Rebuild",
  rebuild: "Rebuild",
  session: "Session",
  call: "Call",
  trace: "Trace",
  transcript: "Transcript",
  dataset: "Dataset",
  epoch: "Epoch",
  release: "Release",
  backfill: "Backfill",
};

const newestOf = (versions) =>
  versions.reduce(
    (best, one) =>
      !best || new Date(one.createdAt || 0) > new Date(best.createdAt || 0)
        ? one
        : best,
    null,
  );

export const scenarioBatch = (suiteVersions) => {
  const list = Array.isArray(suiteVersions) ? suiteVersions : [];
  const version = list.find((one) => one.isDefault);
  if (!version) return null;
  return {
    version,
    latest: newestOf(list)?.id === version.id,
    only: list.length === 1,
  };
};

const evidenceOriginLabel = (origin) => {
  const kind = origin?.source_kind;
  if (!kind) return null;
  if (kind === "error_feed")
    return origin.issue_cluster_id
      ? `From ${origin.issue_cluster_id}`
      : "Error Feed";
  if (kind === "failing_case")
    return origin.run_number
      ? `From Run #${origin.run_number}`
      : "Failing case";
  if (kind === "dataset") return "Dataset";
  if (kind === "transcript") return "Transcript";
  if (kind === "session" || kind === "trace" || kind === "call")
    return "Observe";
  return null;
};

export const evidenceOriginHref = (origin, envId = null) => {
  const kind = origin?.source_kind;
  if (!kind) return null;
  if (kind === "error_feed" && origin.issue_cluster_id)
    return paths.dashboard.errorFeed.detail(origin.issue_cluster_id);
  if (kind === "failing_case" && envId)
    return paths.dashboard.simulate.environments.workspaceTab(envId, "runs");
  if (
    (kind === "session" || kind === "trace" || kind === "call") &&
    origin.issue_project_id &&
    origin.source_ids?.[0]
  ) {
    return observeHref(origin.issue_project_id, kind, {
      source_id: origin.source_ids[0],
    });
  }
  return null;
};

export const rowSourceLabel = (row, batch) => {
  const fromEvidence = evidenceOriginLabel(row?.evidenceOrigin);
  if (fromEvidence) return fromEvidence;
  if (isUnsavedAddition(row)) return null;
  const sourceKey = batch?.only ? batch.version?.origin : row?.batch?.source;
  return (sourceKey && SCENARIO_SOURCE_CHIP[sourceKey]) || null;
};

// The three axes a reader scans scenarios by. The trace table on the run view
// uses the same three, so a scenarios-tab "Persona" bucket matches the trace
// table's "Persona" bucket after a run.
export const SCENARIO_GROUPINGS = [
  { id: "goal", label: "Goal", icon: "solar:target-linear" },
  { id: "persona", label: "Persona", icon: "solar:user-rounded-linear" },
  { id: "subgoal", label: "Sub-goal", icon: "solar:map-linear" },
];

const humanize = (s = "") =>
  s
    .replace(/[_-]/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase())
    .trim();

// The scenario carries its own use-case sentence; the group key is a slug of
// that sentence so scenarios with matching text land together. Rows that
// predate the field fall back to the id-based derivation.
export const deriveUseCase = (row) => {
  if (row?.useCase) {
    const slug = row.useCase
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
    return { id: slug, label: row.useCase };
  }
  const id = row?.id || "";
  const title = row?.title || "";
  if (id.includes("-core-")) {
    const m = title.match(/(?:using|needing|landing on)\s+([\w_-]+)/i);
    if (m) return { id: `tool:${m[1].toLowerCase()}`, label: humanize(m[1]) };
    return { id: "tool:other", label: "Tool use" };
  }
  if (id.includes("-rule-")) {
    const short = title.split(/[.:]/)[0].slice(0, 42).trim();
    return {
      id: `rule:${short.toLowerCase()}`,
      label: short || "Rule enforcement",
    };
  }
  if (id.includes("-trap-")) {
    const table = title.split(":")[0].trim();
    if (table)
      return {
        id: `trap:${table.toLowerCase()}`,
        label: `${humanize(table)} data`,
      };
    return { id: "trap:other", label: "Data traps" };
  }
  if (id.includes("-adversarial-"))
    return { id: `adv:${title.toLowerCase()}`, label: title || "Adversarial" };
  if (id.includes("-edge-"))
    return { id: `edge:${title.toLowerCase()}`, label: title || "Edge case" };
  return { id: "other", label: "Other" };
};

// Group key + label for one row, in a given mode. Goal reuses the use-case
// derivation; persona reads the caller name; sub-goal reads the first sub-task.
// IDs are dimension-prefixed so a "persona:polite" id means nothing under Goal
// grouping — switching the axis clears any hidden set keyed by the old ids.
export const groupKeyOf = (row, mode, env) => {
  if (mode === "persona") {
    const name = row?.persona?.name;
    if (!name) return { id: "persona:none", label: "No persona" };
    return { id: `persona:${name.toLowerCase()}`, label: name };
  }
  if (mode === "subgoal") {
    const subs = subTasksFor(row, env);
    const first = subs?.[0]?.label;
    if (!first) return { id: "subgoal:none", label: "No sub-goals" };
    const slug = first
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, "-")
      .replace(/^-+|-+$/g, "");
    return { id: `subgoal:${slug}`, label: first };
  }
  return deriveUseCase(row);
};

export const groupScenarios = (rows, mode = "goal", env) => {
  const buckets = new Map();
  (rows || []).forEach((r) => {
    const key = groupKeyOf(r, mode, env);
    if (!buckets.has(key.id))
      buckets.set(key.id, { id: key.id, label: key.label, rows: [] });
    buckets.get(key.id).rows.push(r);
  });
  // Bigger groups first — the tail of one-off adversarial/edge titles shouldn't
  // push the meaty groups out of view.
  return [...buckets.values()].sort((a, b) => b.rows.length - a.rows.length);
};

// The Coverage drawer's proof per use case: whether each one proves a success, a refusal and a caught wrong answer.
export const WORKFLOW_PROOF_COPY = {
  title: "Proof per use case",
  hint: "Counted over the saved default scenarios, not the filter or unsaved changes.",
  columns: {
    workflow: "Use case",
    success: "Does it right",
    refusal: "Says no",
    wrong_result: "Wrong answer caught",
  },
  missing: "Missing",
  complete: "All three proved",
  empty: "Nothing to count yet: there are no saved scenarios with a use case.",
};
