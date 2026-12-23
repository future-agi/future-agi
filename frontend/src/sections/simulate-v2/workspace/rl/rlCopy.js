/*
  The RL training words and snippets, as dev ships them
  (frontend/src/sections/simulate/environments/workspace/rl/rl.constants.js on
  dev). Every RL screen in the prototype reads its copy from here, so the two
  stay the same.
*/

// The host the trainer kit calls, and the RL API on it.
export const RL_HOST = "https://api.futureagi.com";
export const RL_BASE_URL = `${RL_HOST}/simulate/api/rl/v1`;

// The trainer's view of one lock: its names, and key placeholders until a key
// is made in the drawer (the guide fills those in).
export const snippetValues = (envName) => ({
  envName: envName || "<env_name>",
  modelEnvName: envName || "<env_name>",
  baseUrl: RL_BASE_URL,
  apiKey: "<api key>",
  secretKey: "<secret key>",
});

export const SNIPPETS = {
  install: () => `pip install "agent-learning-kit[trainer-trl]>=0.3.9"`,
  keys: ({ apiKey, secretKey }) =>
    [
      `export FI_API_KEY="${apiKey}"`,
      `export FI_SECRET_KEY="${secretKey}"`,
      `export FI_BASE_URL="${RL_HOST}"`,
    ].join("\n"),
  agentLoop: ({ envName }) =>
    [
      "import fi.alk as alk",
      "",
      "# Train scenarios only.",
      `task = alk.trainer.tasks("${envName}")[0]`,
      "",
      `with alk.trainer.episode("${envName}", task=task) as ep:`,
      '    # Uses ep.prompt(), ep.call("<tool>", **args)',
      '    # and ep.say("<reply>").',
      "    your_agent_loop(ep)",
      "    # result.reward is 1 or 0; skip it when",
      "    # result.usable is False.",
      "    result = ep.finish()",
    ].join("\n"),
  trl: ({ envName }) =>
    [
      "from trl import GRPOConfig, GRPOTrainer",
      "from fi.alk.trainer_adapters.trl import (",
      "    environment_factory,",
      "    train_dataset,",
      ")",
      "",
      "trainer = GRPOTrainer(",
      '    model="<your model>",',
      "    args=GRPOConfig(...),",
      "    train_dataset=train_dataset(",
      `        "${envName}",`,
      '        split="train",',
      "    ),",
      "    environment_factory=environment_factory(",
      `        "${envName}",`,
      '        split="train",',
      "    ),",
      ")",
      "trainer.train()",
    ].join("\n"),
  hosted: ({ modelEnvName }) =>
    [
      "import fi.alk as alk",
      "",
      "run = alk.trainer.start_run(",
      `    "${modelEnvName}",`,
      "    # Must be reachable from the internet.",
      '    policy_base_url="https://<your OpenAI-compatible server>/v1",',
      '    policy_api_key="<key for that server>",',
      "    trials=1,",
      ")",
      "# Each episode has reward 1, 0 or not scored.",
      'episodes = alk.trainer.run_episodes(run["run_id"])',
    ].join("\n"),
  labels: ({ envName }) =>
    [
      "alk.trainer.episode(",
      `    "${envName}",`,
      "    task=task,",
      '    training_run="<run name>",',
      "    # Your trainer's round number and checkpoint.",
      "    round=1,",
      '    checkpoint="<checkpoint>",',
      ")",
      "",
      "# After the episode loop:",
      "from fi.alk import trainer",
      "",
      "trainer.finish_training_run(",
      `    "${envName}",`,
      '    "<run name>",',
      ")",
    ].join("\n"),
  heldOut: ({ baseUrl, modelEnvName, apiKey, secretKey }) =>
    [
      `curl -X POST "${baseUrl}/evaluations" \\`,
      `  -H "X-API-Key: ${apiKey}:${secretKey}" \\`,
      '  -H "Content-Type: application/json" \\',
      "  -d '{",
      `    "env_name": "${modelEnvName}",`,
      '    "checkpoint_id": "<ckpt-12>",',
      '    "mode": "policy_only",',
      '    "trials": 3,',
      '    "policy": {',
      '      "base_url": "https://<your server>/v1",',
      '      "api_key": "<key>",',
      '      "model": "<served model name>"',
      "    }",
      "  }'",
      "",
      `curl "${baseUrl}/evaluations/<evaluation_id>" \\`,
      `  -H "X-API-Key: ${apiKey}:${secretKey}"`,
    ].join("\n"),
};

// Step 3's ways to run a trainer, each with its snippet.
export const RUN_WAYS = [
  { id: "agentLoop", label: "Your agent loop" },
  { id: "trl", label: "With TRL" },
  { id: "hosted", label: "Agent hosted with us" },
];

const scopeLine = (scope, envName) =>
  scope === "environment"
    ? `it works only on ${envName}`
    : "it works on every RL environment in this workspace";

export const RL_COPY = {
  title: "RL training",
  subtitle:
    "Train a model with your own trainer. Each attempt scores 1 if it passes, 0 if not.",
  lock: {
    lockedTitle: (label, at) =>
      at ? `Trains on ${label}, locked ${at}` : `Trains on ${label}`,
    lockedLine: (train, test, reward) =>
      `Train ${train.toLocaleString()} · Test ${test.toLocaleString()} · Reward ${reward}. Test tasks never reach your trainer.`,
    openTitle: "Lock versions first",
    openLine:
      "Locking fixes the tasks, the train/test split and the scorer, so rewards stay comparable.",
    cantLock: "These versions can't be locked yet.",
    viewChecks: "View checks",
  },
  steps: {
    install: {
      title: "Install the kit",
      body: "Once per machine where your trainer runs.",
    },
    key: {
      title: "Add your trainer key",
      body: (scope, envName) =>
        scope === "environment"
          ? `This key works only on ${envName}. The secret shows once.`
          : "One key works on every RL environment in this workspace. The secret shows once.",
    },
    run: {
      title: "Run your trainer on this environment",
      body: "Each attempt gets one task from the train split and is graded when it ends.",
    },
    labels: {
      title: "Name runs and rounds",
      body: "Send with every attempt, so Training runs can group attempts by run, round and checkpoint.",
    },
    heldOut: {
      title: "Score a checkpoint on held-out scenarios",
      body: "Test scenarios run here and never reach your trainer. The second call reads the score.",
    },
  },
  key: {
    scopeLabel: "Key works on",
    scopeWorkspace: "All RL environments in this workspace",
    scopeEnvironment: (envName) => `Only ${envName}`,
    none: "No key yet",
    create: "Create key",
    renew: "New key",
    lockFirst: "Lock versions first",
    earlier: "Your earlier keys keep working until you disable them in Keys.",
  },
  dialog: {
    title: "Copy your key now",
    body: (scope, envName) =>
      `You won't see the secret again. Copy both now; ${scopeLine(scope, envName)}. Both are filled into the commands for this scope until you close this drawer.`,
  },
  facts: {
    endpoint: "Endpoint",
    toolFormat: "Tool format",
    toolFormatValue:
      "ORS by default · OpenAI tools, Anthropic tools or MCP with ?format=",
  },
  ways: {
    title: "Ways to train",
    outside: "Your agent and model outside",
    hosted: "Your agent hosted with us, only the model outside",
    needs: "Needs",
    needsOutside: "An API key",
    needsHosted:
      "An API key, plus your model's URL, key and name, reachable from the internet",
    worksWhen: "Works when",
    worksOutside:
      "The environment's tools are served by us (HTTP or MCP), not functions inside the agent's code",
    worksHosted:
      "The agent reads its model address from OPENAI_BASE_URL (or similar), not hard-coded",
    here: "Here",
    supported: "Supported",
    notSupported: "Not supported",
    unservedUnknown:
      "Which scenarios your own agent can't play shows after its first training session.",
    unplayable: (count) =>
      `Your own agent can't play ${count} scenario${count === 1 ? "" : "s"}`,
    rules:
      "Chat only; voice isn't supported. A lock needs at least 4 test scenarios, so an environment you built needs 11 or more runnable ones.",
  },
  footer: {
    count: (count) => `${count} training run${count === 1 ? "" : "s"}`,
    none: "Runs your trainer sends show in Runs › Training runs",
    seeRuns: "See training runs",
  },
};

// Rates are 0-1; changes come in points.
export const pct = (rate) =>
  rate == null ? "—" : `${Math.round(rate * 100)}%`;
export const pts = (change) =>
  change === 0
    ? "0 pts"
    : `${change > 0 ? "+" : "−"}${Math.abs(change).toLocaleString()} pts`;

// Runs › Training runs.
export const RL_RUNS_COPY = {
  tabBar: (count) =>
    `Held-out score uses ${count ? count.toLocaleString() : "the"} scenarios your trainer never sees.`,
  empty: "No training runs yet.",
  setup: "Set up RL training",
  listening:
    "Listening for your trainer · runs, replays and test scores show here",
  pick: "Select 2 to 5 runs to compare",
  picked: (count) => `${count} selected`,
  compare: "Compare",
  clear: "Clear selection",
  edited: (label) =>
    `Edited since ${label} was locked · training stays on ${label}`,
  otherKind: "Compare models with models, agents with agents",
  compareMax: "Compare up to 5 runs",
  selectRun: (name) => `Select ${name}`,
  openRun: (name) => `Open ${name}`,
  columns: {
    run: "Run",
    started: "Started",
    attempts: "Attempts",
    training: "Training score",
    trainingTip:
      "On scenarios the trainer practises on. Can rise from memorising.",
    heldOut: "Held-out score",
    heldOutTip:
      "On scenarios the trainer never sees. The real measure of progress.",
    trend: "Trend",
    unscored: "Unscored",
    unscoredTip: "Attempts with no grade",
    credits: "Credits",
    status: "Status",
  },
  kinds: { agent: "Your agent", model: "Your model" },
  untagged: "Untagged attempts",
  untaggedDetail: "add run and round to see a curve",
  heldOut: {
    notScored: "Not scored",
    stillTraining: "Still training",
    cancelled: "Cancelled before it finished",
    testing: "Testing",
    notEnough: "not enough to tell",
    range: ([low, high]) => `95% range ${pct(low)} to ${pct(high)}`,
  },
};

// The training runs tables: ten rows a page; the pager shows past ten.
export const RL_PAGE_SIZE = 10;
// compare/ takes at most this many runs.
export const RL_COMPARE_MAX = 5;

// The Overview release card's RL training row.
export const RL_ROW_COPY = {
  open: "Open RL training",
  notLocked: "Lock versions first, so rewards stay comparable.",
  openOn: (label) => `Open on ${label}`,
  stale: "lock is stale",
  runs: (count) => `${count.toLocaleString()} run${count === 1 ? "" : "s"}`,
};

// The Training runs help drawers.
export const RL_HELP_COPY = {
  grading: {
    link: "How grading works",
    title: "How grading works",
    subtitle: "One attempt from a train scenario",
    samples: [
      { id: "pass", label: "A pass" },
      { id: "fail", label: "A fail" },
      { id: "unscored", label: "Not scored" },
    ],
    grade: "Grade",
    reward: "Reward to your trainer",
    pass: {
      grade: "Pass",
      why: "every pass rule held",
      reward: "1",
      detail: (version) =>
        `reward ${version} · plus each rule's name and result`,
    },
    fail: {
      grade: "Fail",
      why: "a pass rule failed",
      reward: "0",
      detail: (version) =>
        `reward ${version} · plus each rule's name and result`,
    },
    unscored: {
      grade: "Not scored",
      why: "the grader couldn't finish, so no rule was checked",
      reward: "None",
      detail: () => "never sent as 0",
    },
    footer: "Checks, judge criteria and reference answers stay on our side.",
    notLocked: "Lock versions first, so rewards stay comparable.",
  },
  locks: {
    title: "Earlier locks",
    subtitle: "Their runs stopped at unlock. Scores stay.",
    line: (text) => `Earlier locks · ${text}`,
    link: "See earlier locks",
    empty: "No earlier locks. A lock shows here once you unlock it.",
    noRuns: "No runs on this lock.",
  },
};

const plural = (count, one) =>
  `${count.toLocaleString()} ${one}${count === 1 ? "" : "s"}`;

// The run view, opened in place from a Training runs row with ?rlRun=<id>.
export const RL_RUN_VIEW_COPY = {
  crumb: "Training runs",
  back: "Back to training runs",
  subtitle: (envName, lockLabel, kind) =>
    [[envName, lockLabel].filter(Boolean).join(" "), "train", kind]
      .filter(Boolean)
      .join(" · "),
  metrics: {
    passRate: "Pass rate",
    attempts: "Attempts",
    notScored: "Not scored",
    credits: "Credits",
  },
  chart: {
    title: "Pass rate by round",
    show: "Show chart",
    hide: "Hide chart",
    round: (round) => `Round ${round}`,
  },
  tabs: {
    scenarios: "Scenarios",
    rules: "Pass rules",
    attempts: "Attempts",
    logs: "Logs",
  },
  scenarios: {
    last20: "Last 20 attempts",
    empty:
      "No attempts in this run yet. Each scenario shows here once your trainer plays it.",
  },
  rules: {
    kinds: { code: "Code", judge: "Judge" },
    failure: (sentence) => `Most common failure: ${sentence}`,
    empty:
      "No scored attempts yet. Pass rules show here once an attempt is graded.",
  },
  attempts: {
    filters: [
      { id: "all", label: "All" },
      { id: "passed", label: "Passed" },
      { id: "failed", label: "Failed" },
      { id: "not_scored", label: "Not scored" },
    ],
    count: (count) => plural(count, "attempt"),
    results: {
      passed: "Passed",
      failed: "Failed",
      not_scored: "Not scored",
      cancelled: "Cancelled",
      running: "Running",
    },
    open: (name) => `Open attempt on ${name}`,
    empty:
      "No attempts in this run yet. They show here as your trainer sends them.",
    emptyFiltered: "No attempts match this filter.",
  },
  logs: {
    open: (name) => `Open the log of ${name}`,
    empty: "No logs yet. Each attempt's log shows here once it starts.",
  },
};

// An attempt's result colour, in the Attempts tab, the logs and the attempt drawer.
export const RL_RESULT_COLOR = {
  passed: "text.secondary",
  failed: "status.danger.fg",
  not_scored: "text.tertiary",
  cancelled: "text.tertiary",
  running: "text.secondary",
};

// The attempt drawer, opened from an Attempts row.
export const RL_ATTEMPT_COPY = {
  subtitle: (attempt) =>
    [
      attempt.round != null && `Round ${attempt.round}`,
      attempt.checkpoint,
      attempt.number != null && `Attempt ${attempt.number}`,
    ]
      .filter(Boolean)
      .join(" · "),
  tabs: { replay: "Replay", logs: "Logs" },
  met: "Met",
  notMet: "Not met",
  notChecked: "Not checked",
  steps: { number: "#", who: "Who", step: "Step" },
  who: { customer: "Customer", agent: "Agent", tool: "Tool" },
  noReplay: "No replay for this attempt yet.",
  noReason: "No reason was sent.",
};

// Compare training runs, opened in place with ?rlCompare=<id>,<id>.
export const RL_COMPARE_COPY = {
  back: "Back to training runs",
  title: "Compare training runs",
  subtitle: (kind, scenarios) =>
    [kind, plural(scenarios, "scenario")].filter(Boolean).join(" · "),
  baseline: "baseline",
  addRun: "Add run",
  full: RL_RUNS_COPY.compareMax,
  remove: "Remove from this comparison",
  removeRun: (name) => `Remove ${name}`,
  scores: { training: "Training score", heldOut: "Held-out score" },
  notEnough: RL_RUNS_COPY.heldOut.notEnough,
  notScored: RL_RUNS_COPY.heldOut.notScored,
  verdicts: {
    heldOut: {
      improved: "Better on held-out scenarios",
      worse: "Worse on held-out scenarios",
      "not enough to tell": "Not enough held-out scores to tell",
    },
    training: {
      improved: "Better on training scenarios",
      worse: "Worse on training scenarios",
      "not enough to tell": "Not enough training scores to tell",
    },
  },
  search: "Search",
  changedVs: (count, name) => `${count} changed vs ${name}`,
  showing: (count) => `showing ${count}`,
  scenario: "Scenario",
  better: (count, name) => `${count} better vs ${name}`,
  worse: (count, name) => `${count} worse vs ${name}`,
  noMatch: "No scenarios match",
  noMatchBody: "Clear the search.",
  empty: "No scenarios scored in these runs yet.",
};

// Tight cells, and Run the only column that gives way, so all of them fit
// beside the chat.
export const RL_TABLE_SX = {
  "& th": {
    typography: "s3",
    color: "text.subtitle",
    whiteSpace: "nowrap",
    py: 1,
  },
  "& td": {
    typography: "s2",
    color: "text.secondary",
    whiteSpace: "nowrap",
    py: 0,
    height: 36,
  },
  "& th, & td": { px: 1 },
  "& th:first-of-type, & td:first-of-type": { pl: 1.5 },
  "& th:last-of-type, & td:last-of-type": { pr: 1.5 },
};
// The pager's top line stands in for the last row's.
export const LAST_ROW_OPEN = {
  "& tbody tr:last-of-type td": { borderBottom: 0 },
};
export const RL_NUM_SX = {
  textAlign: "right",
  fontVariantNumeric: "tabular-nums",
};
// Takes the room the others leave, down to minWidth; then the table scrolls.
export const RUN_CELL_SX = { width: "100%", maxWidth: 0, minWidth: 180 };
// A run row's Run cell: name over what it trains, with room above and below.
export const RUN_NAME_CELL_SX = { ...RUN_CELL_SX, "&&": { py: 0.75 } };
