import { simulateApiHarnessEnvironmentsEvidenceImportsBodyIdsMax } from "src/generated/api-contracts/api.zod";
import type {
  ColumnRole,
  DraftGoal,
  ImportKind,
  StartingData,
} from "./sourcePanel";

// What the Add scenarios panels and their shared Draft settings step say.
// Goal and starting-data words follow the design; the rest is ours.

export const DRAFT_BATCH = 20;
export const MAX_IMPORT_CASES =
  simulateApiHarnessEnvironmentsEvidenceImportsBodyIdsMax;

const count = (n: number) => n.toLocaleString("en-US");
const plural = (n: number, one: string, many = `${one}s`) =>
  n === 1 ? one : many;

const NOUN: Record<ImportKind, string> = {
  session: "session",
  trace: "trace",
  call: "call",
  error_feed: "situation",
  failing_case: "failing case",
  dataset: "row",
  transcript: "transcript",
};

export const sourceNoun = (kind: ImportKind, n: number) =>
  plural(n, NOUN[kind]);

export interface GoalOption {
  id: DraftGoal | "replay" | "pattern";
  label: string;
  keeps: string;
  makes: string;
  needs: string;
  later?: boolean;
}

export const GOALS: GoalOption[] = [
  {
    id: "reproduce",
    label: "Reproduce the failure",
    keeps:
      "The triggering situation, what the caller said and the failure evidence",
    makes:
      "What should have happened — written from the policy, never copied from the agent's answer",
    needs: "The starting state of the records, for an exact reproduction",
  },
  {
    id: "preserve",
    label: "Keep a success as a regression",
    keeps: "The workflow that worked, step by step",
    makes:
      "Explicit checks — an observed success still needs a reviewed expected outcome",
    needs: "Tool calls and their responses",
  },
  {
    id: "replay",
    label: "Replay the conversation",
    keeps: "The caller's words, said verbatim, and the recorded tool responses",
    makes: "Nothing — but it can't recreate state the trace didn't record",
    needs: "A transcript; tool responses to replay them",
    later: true,
  },
  {
    id: "variants",
    label: "Make variations",
    keeps: "A link to the trace each one comes from",
    makes:
      "Neighbouring cases — changed data, ambiguity, a tool failing, a pushy caller — labelled Generated, never as something that happened",
    needs: "A transcript",
  },
  {
    id: "pattern",
    label: "Pull out a common pattern",
    keeps: "Every trace as a source, and which ones didn't fit",
    makes: "One situation that stands for the group",
    needs: "Two or more traces with the same symptom",
    later: true,
  },
];

export const STARTING_DATA: Record<
  StartingData,
  { label: string; detail: string }
> = {
  synthetic: {
    label: "Make it up",
    detail:
      "We fill in the accounts and records, and label every result as made up.",
  },
  conversation: {
    label: "Conversation-only test",
    detail:
      "Conversation only — no starting state, so checks on records are Unmeasured",
  },
  blocked: {
    label: "Keep blocked",
    detail: "Blocked — not runnable until the starting state is settled",
  },
};

// One scenario per source, except failing-case variations.
export const draftCount = (
  sources: number,
  goal: DraftGoal | null,
  variationsPerCase = 1,
) => {
  if (variationsPerCase > 1) return sources * variationsPerCase;
  return goal === "variants" ? sources * 2 : sources;
};

export const batchCount = (drafts: number) => Math.ceil(drafts / DRAFT_BATCH);

export const SETTINGS_COPY = {
  selection: (kind: ImportKind, n: number, label?: string) => {
    if (kind === "dataset")
      return `${count(n)} ${sourceNoun(kind, n)} from ${label}`;
    if (kind === "transcript") return `${count(n)} ${sourceNoun(kind, n)}`;
    if (kind === "error_feed")
      return `${count(n)} ${sourceNoun(kind, n)} from Error Feed`;
    if (kind === "failing_case")
      return `${count(n)} ${sourceNoun(kind, n)}${label ? ` from ${label}` : ""}`;
    return `${count(n)} ${sourceNoun(kind, n)} from Observe`;
  },
  changeSelection: "Change selection",
  moreIds: (k: number) => `and ${count(k)} more`,
  observeScope: ({
    projectName,
    kind,
    everyMatching,
    simulated,
  }: {
    projectName: string;
    kind: ImportKind;
    everyMatching: boolean;
    simulated: boolean;
  }) =>
    [
      `Project ${projectName}`,
      everyMatching
        ? `every ${NOUN[kind]} matching your filter in Observe`
        : null,
      simulated ? "simulated calls, not production" : null,
      "only these — new ones arriving or a changed filter won't change this import",
    ]
      .filter(Boolean)
      .join(" · "),
  errorFeedScope: (projectName: string, issues: number) =>
    [
      `Project ${projectName}`,
      `${count(issues)} ${plural(issues, "issue")}`,
      "personal data is replaced before anything is saved",
    ].join(" · "),
  failingScope: (runNumber: number, variations: number) =>
    `Run #${runNumber} · ${count(variations)} ${plural(variations, "variation")} per failing case`,
  goalHeading: "What should the new scenarios be?",
  keepsMakes: (goal: GoalOption) =>
    `Keeps: ${goal.keeps}. Makes: ${goal.makes}.`,
  needs: (goal: GoalOption) => `Needs: ${goal.needs}`,
  comesLater: "Comes later",
  variationsHeading: "Variations per failing case",
  variationsHelp:
    "Each variation keeps the same goal and checks, with a different caller, wording, and starting records.",
  reproduceLabel: "Check drafts on today's agent before adding",
  reproduceHelp: (trialsPerDraft: number, totalTrials: number) =>
    `Runs a private check (${count(trialsPerDraft)} ${plural(trialsPerDraft, "trial")} per draft · ${count(totalTrials)} ${plural(totalTrials, "simulation trial")} total) after drafting finishes. Uses simulation credits. Results never pollute Runs.`,
  reproduceSkipped:
    "Drafts land in review immediately without running a check first.",
  startingHeading: "Starting data",
  startingSummary: (label: string) =>
    `When a trace has no starting state: ${label}`,
  startingChange: "Change",
  startingDone: "Done",
  startingLabel: "When the record has no starting state",
  whereHeading: "Where they go",
  into: (envName: string) =>
    `Into ${envName} — as drafts to review before they join the suite.`,
  suite: "Suite",
  suitePlaceholder: "e.g. Refund regressions",
  suiteHelp: "A new suite is made if it doesn't exist",
  tags: "Tags",
  tagsPlaceholder: "from-production, refunds",
  tagsHelp: "Comma-separated",
  productionDisabledHelp:
    "Disabled because your workspace turned off scenarios from production.",
  create: (drafts: number, goal?: GoalOption | null) =>
    goal
      ? `Create ${count(drafts)} ${plural(drafts, "draft")} · ${goal.label.toLowerCase()}`
      : `Create ${count(drafts)} ${plural(drafts, "draft")}`,
  // The D3 warning, shown before the click: the size and the cost.
  batches: (
    kind: ImportKind,
    sources: number,
    drafts: number,
    batches: number,
  ) => {
    const what =
      drafts === sources
        ? `${count(sources)} ${sourceNoun(kind, sources)}`
        : `${count(drafts)} variations of ${count(sources)} ${sourceNoun(kind, sources)}`;
    return batches > 1
      ? `Drafts ${what} in ${count(batches)} batches of ${DRAFT_BATCH}. Each batch uses credits. You can stop at any time; drafts already made are kept.`
      : `Drafts ${what} in one batch. It uses credits.`;
  },
  draftFailed:
    "The import is saved, but drafting didn't start. It waits in Draft imports.",
  retry: "Retry",
  nothingToDraft: (kind: ImportKind) =>
    `None of these ${sourceNoun(kind, 2)} can be drafted. Change the selection to go on.`,
  alreadyThere: "Already in this environment, or the same as one that is.",
  noReason: "It couldn't be read.",
  overCap: `An import takes up to ${count(MAX_IMPORT_CASES)} cases. Pick fewer.`,
};

export const ROLE_LABELS: Record<ColumnRole, string> = {
  request: "Caller's request",
  account: "Account",
  persona: "Persona",
  expected: "Expected outcome",
  record: "Record",
  ignore: "Ignore",
};

export const DATASET_COPY = {
  title: "From a dataset",
  subtitle: "Each row becomes a draft — you review them before they join",
  stepDataset: "Choose a dataset",
  stepRows: "Pick the rows",
  searchDatasets: "Search datasets",
  datasetLine: (rows: number, tag: string) =>
    `${count(rows)} ${plural(rows, "row")} · ${tag}`,
  // Dataset.source as a word.
  sourceTags: {
    build: "Created",
    sdk: "Imported",
    observe: "From Observe",
    demo: "Sample",
    experiment_snapshot: "Experiment",
    scenario: "Scenarios",
    knowledge_base: "Knowledge base",
    graph: "Agent graph",
  } as Record<string, string>,
  header: (rows: number, columns: number, updated: string | null) =>
    [
      `${count(rows)} ${plural(rows, "row")}`,
      `${count(columns)} ${plural(columns, "column")}`,
      updated ? `updated ${updated}` : null,
    ]
      .filter(Boolean)
      .join(" · "),
  copiedIn: "copied in when added",
  copiedInHelp:
    "Copies these rows in; later dataset edits don't change the scenarios.",
  continue: (n: number) =>
    n ? `Continue with ${count(n)} ${plural(n, "row")}` : "Pick rows",
  searchRows: "Search rows",
  rowCount: (n: number) => `${count(n)} ${plural(n, "row")}`,
  rowMatch: (m: number, n: number) =>
    `${count(m)} of ${count(n)} ${plural(n, "row")} match`,
  picked: (k: number) => `${count(k)} picked`,
  selectAll: (n: number) => `Select all ${count(n)}`,
  clearSelection: "Clear",
  hint: "Each column's header sets what it becomes in the scenario.",
  roleFor: (column: string) => `What ${column} becomes`,
  pickRow: (n: number) => `Pick row ${n}`,
  needsRequest:
    "Set one column to Caller's request — it's what each scenario's caller asks for.",
  overCap: `An import takes up to ${count(MAX_IMPORT_CASES)} rows. Pick fewer, or search to narrow them.`,
  // A search's Select all read as many matches as one import takes, and more
  // were left unread: unticking can't bring those picks under the limit.
  matchCap: `More rows match than an import takes (up to ${count(MAX_IMPORT_CASES)}). Clear the selection, then search to narrow them.`,
  leftOutCap: `An import can leave out up to ${count(MAX_IMPORT_CASES)} rows, counting the ones already added or drafted. Search to narrow them instead.`,
  heldColumn: "In this environment",
  heldError: "Couldn't check which rows are already added or drafted here.",
  heldTruncated:
    "Not all the rows already added or drafted here are marked: there are too many to show. You can't select every row at once, and rows you pick one by one may include some already here.",
  chooseDataset: "Choose a dataset to see its rows.",
  noDatasets: "No datasets in this workspace yet.",
  uploadFile: "Upload a CSV or JSON",
  noMatch: "No datasets match.",
  noRows: "This dataset has no rows yet.",
  noRowsMatch: "No rows match.",
  moreRows: (n: number) => `Show ${count(n)} more`,
  loadError: "Couldn't load the datasets.",
  rowsError: "Couldn't load this dataset's rows.",
  retry: "Retry",
};

export const UPLOAD_COPY = {
  title: "Upload transcript or file",
  modeTranscript: "Transcript",
  modeFile: "CSV / JSON",
  transcriptSub:
    "Upload transcripts with Customer: / Agent: lines — personal data is replaced at review",
  fileSub:
    "Upload CSV or JSON with a prompt column (and expected, if you have it) — a row isn't a whole conversation",
  continue: (n: number) =>
    n
      ? `Continue with ${count(n)} ${plural(n, "transcript")}`
      : "Add a transcript",
  fileDrop: "Choose a CSV or JSON file, or drag & drop it here",
  fileFormats:
    "One row per scenario: a column with the caller's request, and the expected outcome if you have it",
  fileNote: (name: string) =>
    `The file becomes a dataset named ${name}, so you can reuse it.`,
  reading: "Reading the file",
  wrongFile: (name: string) => `${name} isn't a .csv or .json file.`,
  fileError: "Couldn't read this file.",
};
