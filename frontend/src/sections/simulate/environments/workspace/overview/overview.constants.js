import PropTypes from "prop-types";
import {
  getPacks,
  getRows,
} from "src/api/simulate-environments/_fixtures/scenarioPool";

// Every copy string the Overview surface renders.
export const OVERVIEW_COPY = {
  worldKind: {
    label: "Simulated",
    short: ": tool calls are answered by this world, inside our sandbox",
    tip: "Tool calls are answered by this environment's world in our sandbox.",
  },
  scenarioPacks: (packs, scenarios) =>
    `${packs} ${packs === 1 ? "pack" : "packs"} · ${scenarios} ${scenarios === 1 ? "scenario" : "scenarios"}`,
  manageVersionsSubtitle:
    "Manage the agent versions running against this environment",
  facts: {
    scenarioPacks: "Scenario packs",
    channel: "Channel",
    domain: "Domain",
    connector: "Connector",
    direction: "Direction",
    source: "Source",
    mode: "Mode",
    imageDigest: "Image digest",
    inspected: "Inspected",
    runtime: "Runtime",
    suppliedArtifacts: "Supplied artifacts",
    reinspectImage: "Re-inspect image",
  },
  capabilities: "Capabilities",
  world: "The world",
  toolsTitle: "Tools",
  toolsConnected: (n) =>
    `${n} actions your agent declared, with the arguments it really takes`,
  toolsDisconnected: "Read from your agent once it connects",
  noToolsTitle: "No tools yet",
  noToolsBody: "Tool definitions come from the agent.",
  connectAgent: "Connect agent",
  noArguments: "no arguments",
  hardRulesTitle: "Hard rules",
  hardRulesSubtitle:
    "Told to the agent, graded afterwards. Hover a badge for where it was found",
  noRules:
    "No rules yet. Add them on the Contract tab or as the agent introduces them.",
  useCasesTitle: "Use cases",
  useCasesSubtitle: "What it is actually for",
  amendmentsTitle: "Amendments",
  amendmentsSubtitle: "Changed after reading, each with its reason",
  amendmentsEmpty: "No amendments. Nothing was changed after reading.",
  seededTitle: "Seeded data",
  dependsTitle: "What it depends on",
  dependsSubtitle:
    "What the environment builds, and the services the agent calls",
  dependsBuilt: "Built and torn down with the environment",
  dependsRuntime: "Services the agent calls",
  seedBlurb: (rows) =>
    `${rows.toLocaleString()} ${rows === 1 ? "row" : "rows"}, rebuilt fresh for every task.`,
  usedBy: (name) => `used by ${Array.isArray(name) ? name.join(", ") : name}`,
  moreNames: (n) => `+${n} more`,
  showFewer: "Show fewer",
  emptyTable: "Empty",
  startingTitle: "Starting data",
  startingShow: "Show the starting data",
  startingHide: "Hide the starting data",
  startingFile: "base_environment",
  startingViews: { grid: "Grid", json: "JSON" },
  startingViewLabel: "Show the starting data as",
  searchRows: "Search rows",
  rowCount: (n) => `${n.toLocaleString()} ${n === 1 ? "row" : "rows"}`,
  rowMatch: (m, n) =>
    `${m.toLocaleString()} of ${n.toLocaleString()} ${n === 1 ? "row matches" : "rows match"}`,
  noRowsMatch: "No rows match.",
  searchJson: "Search the starting data",
  matchAt: (at, n) =>
    n
      ? `${at.toLocaleString()} of ${n.toLocaleString()} ${n === 1 ? "match" : "matches"}`
      : "No matches.",
  previousMatch: "Previous match",
  nextMatch: "Next match",
};

// The agent summary (test-subject) card copy.
export const SOURCE_READ_COPY = {
  title: "Read from source",
  tools: "Tools",
  toolsHint: "from the agent config & call-graph",
  rules: "Rules",
  rulesHint: "hard constraints the agent must hold",
  count: (n) => `${n} found`,
};

// Display names for the real connector (§1/§6 `settings.agent.connector`, or
// the agent definition's provider). Falls back to the raw value when unmapped.
export const CONNECTOR_LABEL = {
  livekit: "LiveKit",
  vapi: "Vapi",
  retell: "Retell",
  retell_chat: "Retell (chat)",
  phone: "Phone",
  http: "Chat endpoint",
  chat_endpoint: "Chat endpoint",
  cua_endpoint: "Remote CUA endpoint",
  auto: "Auto",
};

export const CHAT_CONNECTORS = ["http", "chat_endpoint", "retell_chat"];

// Where the agent was read from (`settings.source.kind`). A repository also
// names itself and its ref.
export const SOURCE_LABEL = {
  github: "GitHub",
  archive: "Uploaded folder",
  provider: "Hosted platform",
  remote: "Endpoint",
  public_benchmark: "Public benchmark",
};
export const sourceLabel = (source) => {
  if (!source?.kind) return null;
  const base = SOURCE_LABEL[source.kind] || source.kind;
  if (source.kind !== "github" || !source.repository) return base;
  return `${source.repository}${source.ref ? `@${source.ref}` : ""}`;
};

// How the agent is run (`settings.agent.mode`).
export const MODE_LABEL = {
  connect_only: "Connect only",
  environment_backed: "Environment backed",
  provider_import: "Imported from the platform",
};

// Inbound / outbound, for a voice agent's call direction.
export const DIRECTION_LABEL = { inbound: "Inbound", outbound: "Outbound" };

export const AGENT_SUMMARY_COPY = {
  label: "Test subject",
  tests: "Tests",
  more: "More agent actions",
  commitAt: (ref, sha) =>
    [ref, sha && `@ ${sha.slice(0, 7)}`].filter(Boolean).join(" "),
  sourceKind: {
    github: "GitHub",
    archive: "Uploaded folder",
    vapi: "Vapi",
    retell: "Retell",
    livekit: "LiveKit",
    phone: "Phone",
  },
  simulated: "Simulated",
  connectOnly: "Answered by your systems",
  defaultPinned: (label) => `default ${label}`,
  defaultProduction: "default: production",
  viewAgent: "View agent",
  versions: (n) => `${n} ${n === 1 ? "version" : "versions"}`,
  connected: "Connected",
  noAgentTitle: "No agent attached",
  agentTitle: (name, label) =>
    [name || "Agent", label].filter(Boolean).join(" "),
  lockedBody:
    "Seeded baseline shipped with this template. Fork the environment to add your own agent versions.",
  portableBody:
    "This environment is portable. Attach an agent as the test subject; you can swap in different agents later without rebuilding the env.",
  fork: "Fork to edit",
  manage: "Manage versions",
  attach: "Attach agent",
  viewPrompt: "View prompt",
  promptTitle: (name) => `${name || "Agent"} · prompt`,
  promptLines: (n) => `${n} ${n === 1 ? "line" : "lines"}`,
  copyPrompt: "Copy prompt",
  copied: "Copied to clipboard",
  copyFailed: "Couldn't copy the prompt",
  connect: "Connect agent",
  tracingNudge:
    "Link a tracing project on the agent's page to see its traces with each run.",
};

// The environment shape Overview reads. Local PropTypes.shape (Phase-2 owns the
// shared workspace.shapes.js, which this task does not touch).
export const ENV_SHAPE = PropTypes.shape({
  id: PropTypes.string,
  name: PropTypes.string,
  surface: PropTypes.string,
  domain: PropTypes.string,
  domainTag: PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }),
  description: PropTypes.string,
  tools: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string,
      desc: PropTypes.string,
      args: PropTypes.arrayOf(PropTypes.string),
      origin: PropTypes.shape({
        kind: PropTypes.string,
        path: PropTypes.string,
        field: PropTypes.string,
        line: PropTypes.number,
      }),
    }),
  ),
  rules: PropTypes.arrayOf(PropTypes.string),
  ruleDetails: PropTypes.arrayOf(PropTypes.object),
  useCaseDetails: PropTypes.arrayOf(PropTypes.object),
  systemPrompt: PropTypes.string,
  systemPromptOrigin: PropTypes.object,
  baseEnvironment: PropTypes.oneOfType([
    PropTypes.object,
    PropTypes.array,
    PropTypes.string,
  ]),
  parallelism: PropTypes.shape({
    requested: PropTypes.number,
    admitted: PropTypes.number,
    effective: PropTypes.number,
    degrade_reasons: PropTypes.arrayOf(PropTypes.string),
  }),
  seed: PropTypes.shape({
    tables: PropTypes.arrayOf(
      PropTypes.shape({
        name: PropTypes.string,
        rows: PropTypes.number,
        note: PropTypes.string,
      }),
    ),
  }),
  containerImage: PropTypes.shape({
    imageRef: PropTypes.string,
    digest: PropTypes.string,
    runtime: PropTypes.string,
    inspectedAt: PropTypes.string,
    artifactSources: PropTypes.shape({
      tables: PropTypes.string,
      tools: PropTypes.string,
    }),
  }),
  benchmarkRelease: PropTypes.object,
  upstreamUpdate: PropTypes.object,
});

export const ENV_STATE_SHAPE = PropTypes.shape({
  agent: PropTypes.shape({
    via: PropTypes.string,
    values: PropTypes.shape({
      sdkEndpoint: PropTypes.string,
      endpoint: PropTypes.string,
    }),
  }),
  scenarios: PropTypes.arrayOf(
    PropTypes.shape({
      persona: PropTypes.shape({
        slug: PropTypes.string,
        name: PropTypes.string,
      }),
    }),
  ),
  evals: PropTypes.arrayOf(PropTypes.shape({ id: PropTypes.string })),
  runs: PropTypes.arrayOf(PropTypes.shape({ id: PropTypes.string })),
  // A keyed map of tool name → the effect the reader confirmed for it.
  toolResolutions: PropTypes.objectOf(PropTypes.string),
});

// The environment in force for this Overview: depth (difficulty) is editable on
// the Scenarios step, so report what is set rather than what the world shipped
// with. Ports the designer's effectiveEnv (rlContract.js) without owning it.
export const effectiveEnv = (env, envState) => ({
  ...env,
  difficulty: envState?.difficulty || env?.difficulty,
});

// Pack + scenario counts for the Fact strip. Ports the designer's packStats
// (scenarios.js) over the exported getPacks/getRows so the fixture stays owned
// by its own module.
export const packStatsFor = (env) => {
  const packs = getPacks(env);
  return {
    packs: packs.length,
    scenarios: packs.reduce(
      (total, pack) => total + getRows(pack.id, env).length,
      0,
    ),
  };
};

const isPlainObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

const rowCountOf = (rows) => {
  if (Array.isArray(rows)) return rows.length;
  if (!isPlainObject(rows)) return null;
  const records = Object.values(rows);
  return records.length && records.every(isPlainObject) ? records.length : null;
};

// One starting-data collection as grid rows and columns: the keys the rows
// carry, in the schema's order and with its types where it has them. Schema
// entries no row carries (table constraints such as primary_key) are left out.
export const startingTable = (collection, schemaColumns) => {
  const records = Array.isArray(collection)
    ? collection
    : Object.values(collection || {});
  const rows = records.map((row) =>
    isPlainObject(row) ? row : { value: row },
  );
  const keys = new Set(rows.flatMap((row) => Object.keys(row)));
  const columns = (Array.isArray(schemaColumns) ? schemaColumns : [])
    .filter((c) => keys.delete(c.name))
    .map((c) => ({ name: c.name, type: c.type }));
  keys.forEach((name) => columns.push({ name, type: null }));
  return { rows, columns };
};

export const startingCollections = (baseEnvironment) =>
  isPlainObject(baseEnvironment)
    ? Object.entries(baseEnvironment)
        .map(([name, rows]) => ({ name, rows: rowCountOf(rows) }))
        .filter((collection) => collection.rows !== null)
    : [];

export const ruleRowsFor = (env) =>
  (env?.rules || []).map((subject, i) => ({
    id: `rule-${i}`,
    subject,
    origin: (env?.ruleDetails || []).find((detail) => detail.text === subject)
      ?.origin,
  }));

// The getting-started checklist copy. Steps are static prose; the counts and
// env name are folded in at render.
export const CHECKLIST_COPY = {
  title: "Next steps",
  subtitle: (done, total) =>
    `${done} of ${total} complete, ${total - done} left to run your first simulation`,
  connectSubtitle: "Connect your agent to start testing.",
  created: {
    title: "Environment created",
    body: (name) => `${name} is set up and ready for configuration.`,
  },
  agent: {
    title: "Connect an agent",
    body: "Wire your agent so it can act against the environment. This flow lets you connect one after the fact.",
    cta: "Connect agent",
  },
  scenarios: {
    title: "Add scenarios",
    body: "Tasks the agent has to complete. Add a few concrete cases the run will grade against.",
    cta: (n) => (n > 0 ? `${n} added - add more` : "Add scenarios"),
  },
  evals: {
    title: "Add evaluations",
    body: "Graders that decide whether each run passed. Pick from the library or author your own.",
    cta: (n) => (n > 0 ? `${n} added - add more` : "Add evaluations"),
  },
  run: {
    title: "Run your first simulation",
    body: "Kick off a run. You'll see the transcript, tool calls, and eval verdicts land in real time.",
    cta: "Run simulation",
  },
};

// The seeded tables the agent works with. The harness's own bookkeeping
// tables (`_alk_tool_trace`, `harness_seed_sentinel`) share the store but
// aren't the agent's world, so they stay out of Seeded data.
export const isHarnessTable = (name = "") =>
  name.startsWith("_") || name.startsWith("harness_");
export const worldTables = (env) =>
  (env?.seed?.tables || []).filter((t) => !isHarnessTable(t.name));

// The locked-version card: lock the default versions so scores on them stay comparable.
// A locked pair as the copy names it: "environment v3, scenarios v2".
export const lockPair = (environmentLabel, suiteLabel) =>
  [
    environmentLabel && `environment ${environmentLabel}`,
    suiteLabel && `scenarios ${suiteLabel}`,
  ]
    .filter(Boolean)
    .join(", ") || "these versions";

export const LOCK_COPY = {
  title: (pair, locked) => (locked ? `Locked: ${pair}` : `Lock ${pair}`),
  subtitleLocked: "Edits make a new, unlocked version.",
  subtitleOpen:
    "Lock these versions to freeze their scenarios, splits and scorer environment.",
  status: { ready: "Ready", blocked: "Can't lock yet" },
  head: { check: "Check", proves: "What it proves", result: "Result" },
  reference: {
    label: "Reference passes",
    proves: "The reference solution passes every scenario.",
    passed: "Passed",
    failed: "Failed",
    unproved: "Not proved",
  },
  // Mapped judges stay editable, so the line names the scorer environment rather
  // than claim the scorer is frozen.
  lockedLine: (label, at, train, test, environmentLabel) =>
    [
      `Lock ${label}`,
      at,
      `Train ${train}`,
      `Test ${test} scenarios`,
      environmentLabel && `scorer environment ${environmentLabel}`,
    ]
      .filter(Boolean)
      .join(" · "),
  readyLine: (train, test) =>
    `Train ${train} · Test ${test} scenarios once locked.`,
  lock: "Lock versions",
  addScenarios: "Add scenarios",
  viewer: "You don't have permission to lock versions.",
  unlock: "Unlock",
  lockTitle: (pair) => `Lock ${pair}?`,
  lockBody:
    "The scenarios, their train and test splits and the scorer environment freeze. Each scenario keeps its split in every later lock. Edits make a new, unlocked version. A locked environment cannot be deleted until an admin unlocks it.",
  lockAction: "Lock versions",
  unlockTitle: (pair) => `Unlock ${pair}?`,
  // Earlier locks lists only the newest unlocked ones, so the body promises no place there.
  // Said for every lock: whether a training run is still going isn't known here.
  unlockBody: (label) =>
    `Lock ${label} is kept and its scores stay. If training runs are running on it, they stop, and their attempts still running end Not scored. Each scenario keeps its train and test split.`,
  unlockAction: "Unlock versions",
  earlier: "Earlier locks",
  showMore: (stillLocked) =>
    `Show more${stillLocked > 0 ? ` · ${stillLocked} still locked` : ""}`,
  showFewer: "Show fewer",
  comparedCounts: (own, ready) =>
    `This environment: Train ${own.train} · Test ${own.test}. Ready environment: Train ${ready.train} · Test ${ready.test}.`,
  // An environment built from a ready one: whether its scores compare with every other
  // lock of that ready environment, or start a new comparison line (a copy or an edit).
  /**
   * @param {string} name
   * @param {boolean | null} comparable
   * @returns {{ badge: string, role: "success" | "warning", line: string }}
   */
  comparison: (name, comparable) =>
    comparable
      ? {
          badge: "Comparable",
          role: "success",
          line: `Same Test scenarios, split and scorer as the ready environment ${name}. Compare runs that cover the same Test cases.`,
        }
      : {
          badge: "Not comparable",
          role: "warning",
          line: `Changed content or incomplete Test coverage for ${name}. Scores do not represent the full ready benchmark.`,
        },
  // An unlocked row says so; a locked one adds nothing.
  earlierLine: (lockedVersion, at) =>
    `Lock ${lockedVersion.label} · ${lockPair(lockedVersion.environmentLabel, lockedVersion.suiteLabel)} · ${at}${lockedVersion.unlockedAt ? " · unlocked" : ""}`,
};

// agent vN · repo@ref · commit · environment vN · scenarios vN
export const versionLine = (defaults) => {
  const source = defaults?.agent?.source || {};
  const repo = source.repository
    ? [source.repository, source.ref].filter(Boolean).join("@")
    : null;
  return [
    defaults?.agent?.label && `agent ${defaults.agent.label}`,
    repo,
    source.commit_sha?.slice(0, 7),
    defaults?.environment?.label && `environment ${defaults.environment.label}`,
    defaults?.suite?.label && `scenarios ${defaults.suite.label}`,
  ]
    .filter(Boolean)
    .join(" · ");
};
