/*
  What the Add scenarios panels and their shared Draft settings step say —
  ported from the real build (PR #5137, evidence/importCopy.ts) so the
  prototype reads the same. Limits are the API contract's.
*/

export const DRAFT_BATCH = 20;
export const MAX_IMPORT_CASES = 2000;
export const SUITE_CHARS = 120;
export const MAX_TAGS = 10;
export const TAG_CHARS = 40;
export const ROWS_PAGE = 30;

const count = (n) => Number(n || 0).toLocaleString("en-US");
const plural = (n, one, many = `${one}s`) => (n === 1 ? one : many);

const NOUN = {
  session: "session",
  trace: "trace",
  call: "call",
  dataset: "row",
  transcript: "transcript",
};
export const sourceNoun = (kind, n) => plural(n, NOUN[kind] || "trace");

/* The real build marks Replay and Pattern "Comes later"; the prototype drafts
   both today, so all five are offered. */
export const GOALS = [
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
    min: 2,
  },
];

export const STARTING_DATA = {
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

/* Variations are two drafts per source; a pattern is one for all of them. */
export const draftCount = (sources, goal) =>
  goal === "variants"
    ? sources * 2
    : goal === "pattern"
      ? Math.min(sources, 1)
      : sources;

export const batchCount = (drafts) => Math.ceil(drafts / DRAFT_BATCH);

export const splitTags = (text) =>
  String(text || "")
    .split(",")
    .map((t) => t.trim())
    .filter(Boolean);

export const SETTINGS_COPY = {
  selection: (kind, n, datasetName) => {
    if (kind === "dataset")
      return `${count(n)} ${sourceNoun(kind, n)} from ${datasetName}`;
    if (kind === "transcript") return `${count(n)} ${sourceNoun(kind, n)}`;
    return `${count(n)} ${sourceNoun(kind, n)} from Observe`;
  },
  changeSelection: "Change selection",
  moreIds: (k) => `and ${count(k)} more`,
  observeScope: ({ projectName, kind, everyMatching, simulated }) =>
    [
      projectName ? `Project ${projectName}` : null,
      everyMatching
        ? `every ${NOUN[kind]} matching your filter in Observe`
        : null,
      simulated ? "simulated calls, not production" : null,
      "only these — new ones arriving or a changed filter won't change this import",
    ]
      .filter(Boolean)
      .join(" · "),
  goalHeading: "What should the new scenarios be?",
  keepsMakes: (goal) => `Keeps: ${goal.keeps}. Makes: ${goal.makes}.`,
  needs: (goal) => `Needs: ${goal.needs}`,
  startingHeading: "Starting data",
  startingLabel: "When the record has no starting state",
  whereHeading: "Where they go",
  into: (envName) =>
    `Into ${envName} — as drafts to review before they join the suite.`,
  suite: "Suite",
  suitePlaceholder: "e.g. Refund regressions",
  suiteHelp: "A new suite is made if it doesn't exist",
  tags: "Tags (optional)",
  tagsPlaceholder: "risk=refund, source=production",
  tagsHelp: "Comma-separated. Tags only describe and filter",
  production: "From production — these become regression tests",
  notProduction: "Not tagged as production — these become tests",
  tagProduction: (name) => `Tag ${name} as production`,
  create: (drafts, goal) =>
    goal
      ? `Create ${count(drafts)} ${plural(drafts, "draft")} · ${goal.label.toLowerCase()}`
      : `Create ${count(drafts)} ${plural(drafts, "draft")}`,
  batches: (kind, sources, drafts, batches) => {
    const what =
      drafts === sources
        ? `${count(sources)} ${sourceNoun(kind, sources)}`
        : `${count(drafts)} variations of ${count(sources)} ${sourceNoun(kind, sources)}`;
    return batches > 1
      ? `Drafts ${what} in ${count(batches)} batches of ${DRAFT_BATCH}. Each batch uses credits. You can stop at any time; drafts already made are kept.`
      : `Drafts ${what} in one batch. It uses credits.`;
  },
  overCap: `An import takes up to ${count(MAX_IMPORT_CASES)} cases. Pick fewer.`,
};

export const ROLE_LABELS = {
  request: "Caller's request",
  account: "Account",
  persona: "Persona",
  expected: "Expected outcome",
  record: "Record",
  ignore: "Ignore",
};
/* One column holds the request, and one at most the expected outcome. */
export const ROLES_ONCE = new Set(["request", "expected"]);

const NAME_RULES = [
  [/(message|request|prompt|question)/, "request"],
  [/(type|tier|segment)/, "account"],
  [/(tone|mood|persona)/, "persona"],
  [/(resolution|expected|outcome|answer)/, "expected"],
  [/_id$/, "record"],
];
const guessRole = (name) =>
  NAME_RULES.find(([rule]) => rule.test(String(name).toLowerCase()))?.[1] ??
  "ignore";

/** Default roles from the column names; the first to claim a once-role keeps it. */
export const guessRoles = (columns) => {
  const taken = new Set();
  return Object.fromEntries(
    columns.map(({ id, name }) => {
      let role = guessRole(name);
      if (ROLES_ONCE.has(role) && taken.has(role)) role = "ignore";
      taken.add(role);
      return [id, role];
    }),
  );
};
export const hasRequest = (roles) =>
  Object.values(roles || {}).includes("request");

/* Its roles as the prototype's dataset → scenario mapping names them. */
export const scenarioRolesOf = (roles) =>
  Object.fromEntries(
    Object.entries(roles || {}).map(([k, v]) => [
      k,
      v === "request" ? "prompt" : v,
    ]),
  );

export const DATASET_COPY = {
  title: "From a dataset",
  subtitle: "Each row becomes a draft — you review them before they join",
  stepDataset: "Choose a dataset",
  stepRows: "Pick the rows",
  searchDatasets: "Search datasets",
  datasetLine: (rows, tag) => `${count(rows)} ${plural(rows, "row")} · ${tag}`,
  header: (rows, columns, updated) =>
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
  continue: (n) =>
    n ? `Continue with ${count(n)} ${plural(n, "row")}` : "Pick rows",
  changeDataset: "Change",
  changeDatasetLabel: "Change dataset",
  searchRows: "Search rows",
  rowCount: (n) => `${count(n)} ${plural(n, "row")}`,
  rowMatch: (m, n) => `${count(m)} of ${count(n)} ${plural(n, "row")} match`,
  picked: (k) => `${count(k)} picked`,
  selectAll: (n) => `Select all ${count(n)}`,
  clearSelection: "Clear",
  hint: "Each column's header sets what it becomes in the scenario.",
  roleFor: (column) => `What ${column} becomes`,
  pickRow: (n) => `Pick row ${n}`,
  needsRequest:
    "Set one column to Caller's request — it's what each scenario's caller asks for.",
  overCap: `An import takes up to ${count(MAX_IMPORT_CASES)} rows. Pick fewer, or search to narrow them.`,
  chooseDataset: "Choose a dataset to see its rows.",
  noDatasets: "No datasets in this workspace yet.",
  uploadFile: "Upload a CSV or JSON",
  noMatch: "No datasets match.",
  noRows: "This dataset has no rows yet.",
  noRowsMatch: "No rows match.",
  moreRows: (n) => `Show ${count(n)} more`,
};

/* A draft's kind, as the review says it. Production traces make one draft
   each: a failing trace reproduces the failure, a good one is kept as a
   regression; the review changes it. */
export const KIND_LABEL = {
  reproduce: "Reproduce the failure",
  preserve: "Keep a success as a regression",
};

/* An Epoch needs this many failing cases to start (under 12 it writes
   variations). */
export const EPOCH_MIN_FAILING = 3;
export const epochNeedLine = (failing) =>
  `An Epoch needs at least ${EPOCH_MIN_FAILING} failing cases. Add ${Math.max(1, EPOCH_MIN_FAILING - failing)} more to run one.`;
