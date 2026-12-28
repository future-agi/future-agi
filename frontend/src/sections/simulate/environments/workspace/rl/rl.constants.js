import { format } from "date-fns";
import { HOST_API } from "src/config-global";
import { ROW_HEIGHT } from "src/theme/sizes";
import { RUNS_PAGE_SIZE } from "src/api/rl-training/trainingRuns";

// Opens the RL training drawer.
export const RL_SETUP_PARAM = "rlSetup";

// The trainer's view of one lock: its names, each a placeholder until known, and key
// placeholders until a key is made in the drawer (the guide fills those in).
// envName serves "your agent outside"; modelEnvName serves "only your model outside".
export const snippetValues = (lock) => ({
  envName: lock?.envName || "<env_name>",
  modelEnvName: lock?.modelEnvName || lock?.envName || "<env_name>",
  // The address the backend serves the RL API on (a separate host where one is set).
  baseUrl: lock?.baseUrl || "<base_url>",
  apiKey: "<api key>",
  secretKey: "<secret key>",
});

// The trainer snippets, laid out as short lines: comments above
// the code they describe, one argument per line, placeholders quoted so each still runs.
// The RL API on this site's host (app, dev, us, eu or local), so the snippets and the
// Endpoint fact agree.

export const SNIPPETS = {
  install: () => `pip install "agent-learning-kit[trainer-trl]>=0.3.9"`,
  // The kit calls prod unless FI_BASE_URL says otherwise.
  keys: ({ apiKey, secretKey }) =>
    [
      `export FI_API_KEY="${apiKey}"`,
      `export FI_SECRET_KEY="${secretKey}"`,
      `export FI_BASE_URL="${HOST_API}"`,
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
  // The run's name ties its episodes together; finish_training_run ends that run.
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
  // The JSON body spans lines inside its single quotes, which the shell keeps as typed.
  heldOut: ({ baseUrl, modelEnvName, apiKey, secretKey }) =>
    [
      `curl -X POST "${baseUrl}/evaluations" \\`,
      `  -H "X-API-Key: ${apiKey}:${secretKey}" \\`,
      '  -H "Content-Type: application/json" \\',
      "  -d '{",
      `    "env_name": "${modelEnvName}",`,
      '    "training_run": "<run name>",',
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
  loadError: "Couldn't load RL training",
  voice: {
    title: "RL training isn't available for voice environments",
    body: "It works with chat environments only.",
  },
  retry: "Try again",
  lock: {
    lockedTitle: (label, at) =>
      at ? `Trains on ${label}, locked ${at}` : `Trains on ${label}`,
    lockedLine: (train, test, reward) =>
      `Train ${train.toLocaleString()} · Test ${test.toLocaleString()} · Reward ${reward}. Test tasks never reach your trainer.`,
    newestLine:
      "Training always uses the newest locked version. Locking a newer one moves new attempts to it, so finish a run before locking again.",
    openTitle: "Lock versions first",
    openLine:
      "Locking fixes the tasks, the train/test split and the scorer, so rewards stay comparable.",
    // When the backend refuses without a message.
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
      body: "Your trainer signs in with a key. The secret shows once.",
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
      // When support/ says off but sends no reason.
      off: "Held-out scoring is off for this environment.",
      unknown:
        "Couldn't check whether held-out scoring is on here. Reopen to try again.",
    },
  },
  key: {
    worksOn: (scope, envName) =>
      scope === "environment"
        ? `Works only on ${envName}`
        : "Works on all RL environments",
    newScope: "New key works on",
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
    apiKey: "API key",
    secretKey: "Secret key",
    errorTitle: "Couldn't create a key",
    done: "Done",
  },
  facts: {
    endpoint: "Endpoint",
    endpointAfterLock: "Shows once you lock versions",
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
    loadError: "Couldn't load this.",
    unplayable: (count) =>
      `Your own agent can't play ${count} scenario${count === 1 ? "" : "s"}`,
    rules:
      "Chat only; voice isn't supported. A lock needs at least 4 test scenarios, so an environment you built needs 11 or more runnable ones.",
  },
  footer: {
    count: (count) => `${count} training run${count === 1 ? "" : "s"}`,
    none: "Runs your trainer sends show in Runs › Training runs",
    loadError: "Couldn't load training runs.",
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

export const API_TRAINS = {
  ownTrainerLoop: "model",
  agentHostedWithUs: "agent",
};

// Runs › Training runs.
export const RL_RUNS_COPY = {
  tabBar: (count) =>
    `Held-out score uses ${count ? count.toLocaleString() : "the"} scenarios your trainer never sees.`,
  runsOn: (label) => `Runs on lock ${label}`,
  loadError: "Couldn't load training runs",
  empty: "No training runs yet.",
  setup: "Set up RL training",
  listening:
    "Listening for your trainer · runs, replays and test scores show here",
  pick: "Select 2 to 5 runs to compare",
  picked: (count) => `${count} selected`,
  compare: "Compare",
  clear: "Clear selection",
  // rl-access lock.stale: a newer environment or scenario version than the lock froze.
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
    creditsTip:
      "Model and token use at standard rates, before plan allowances. 1 credit = $1. Sandbox time isn't included.",
    status: "Status",
  },
  kinds: {
    [API_TRAINS.ownTrainerLoop]: "Your agent",
    [API_TRAINS.agentHostedWithUs]: "Your model",
  },
  // finished isn't in the product's status map; the design reads "Done".
  status: { finished: "Done" },
  partial: "partial",
  partialTip: "Some attempts have no price yet, so this total is partial.",
  untagged: "Untagged attempts",
  untaggedDetail: "add run and round to see a curve",
  rewardVersions: (versions) =>
    `reward ${versions
      .map((version) => version.replace("futureagi.reward.", ""))
      .join(", ")}`,
  notPriced: "Not priced",
  heldOut: {
    notScored: "Not scored",
    stillTraining: "Still training",
    cancelled: "Cancelled before it finished",
    noneLinked: "No held-out test is linked to this run",
    testing: "Testing",
    coverageTooLow: "Not enough test tasks graded",
    notEnough: "not enough to tell",
    // The evaluation ended without a score.
    failed: "The held-out test failed",
    range: ([low, high]) => `95% range ${pct(low)} to ${pct(high)}`,
  },
};

// The training runs tables' first rows per page.
export const RL_PAGE_SIZE = RUNS_PAGE_SIZE;
// The pager's smallest rows-per-page option: a list no longer fits one page at any size.
export const RL_MIN_PAGE_SIZE = 10;

// Tight cells, and Run the only column that gives way, so all of them fit beside the chat.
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
    height: ROW_HEIGHT.default,
  },
  "& th, & td": { px: 1 },
  "& th:first-of-type, & td:first-of-type": { pl: 1.5 },
  "& th:last-of-type, & td:last-of-type": { pr: 1.5 },
};
// The pager's top line stands in for the last row's.
export const LAST_ROW_OPEN = {
  "& tbody tr:last-of-type td": { borderBottom: 0 },
};
// An attempt's result, in the Attempts tab and the attempt drawer alike.
export const RL_RESULT_COLOR = {
  passed: "text.secondary",
  failed: "status.danger.fg",
  not_scored: "text.tertiary",
  cancelled: "text.tertiary",
  running: "text.secondary",
};
export const NUM_SX = {
  textAlign: "right",
  fontVariantNumeric: "tabular-nums",
};
// Takes the room the others leave, down to minWidth; then the table scrolls in its frame.
export const RUN_CELL_SX = { width: "100%", maxWidth: 0, minWidth: 180 };
// A run row's Run cell: name over what it trains, with room above and below the two lines.
// "&&" outranks the table's "& td" padding.
export const RUN_NAME_CELL_SX = { ...RUN_CELL_SX, "&&": { py: 0.75 } };

// The runs table's scroll frame, a container its cells size against: the longest values
// are capped while it is narrow (beside the chat) and show in full once it is wide.
export const RL_RUNS_FRAME_SX = {
  overflowX: "auto",
  containerType: "inline-size",
  containerName: "rl-runs",
};
export const RL_RUNS_WIDE = "@container rl-runs (min-width: 1040px)";
// A capped value: one line, cut with an ellipsis (its OverflowTooltip shows it all).
export const rlCapSx = (maxWidth) => ({
  display: "block",
  maxWidth,
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
  [RL_RUNS_WIDE]: { maxWidth: "none" },
});

export const RL_HEADERS = [
  { label: RL_RUNS_COPY.columns.run, sx: RUN_CELL_SX },
  { label: RL_RUNS_COPY.columns.started },
  { label: RL_RUNS_COPY.columns.attempts, sx: NUM_SX },
  {
    label: RL_RUNS_COPY.columns.training,
    tip: RL_RUNS_COPY.columns.trainingTip,
    sx: NUM_SX,
  },
  { label: RL_RUNS_COPY.columns.heldOut, tip: RL_RUNS_COPY.columns.heldOutTip },
  { label: RL_RUNS_COPY.columns.trend },
  {
    label: RL_RUNS_COPY.columns.unscored,
    tip: RL_RUNS_COPY.columns.unscoredTip,
    sx: NUM_SX,
  },
  // Fixed, so the skeleton's columns sit where the loaded ones do: Credits fits
  // "partial 00.0", Status a Running badge.
  {
    label: RL_RUNS_COPY.columns.credits,
    tip: RL_RUNS_COPY.columns.creditsTip,
    sx: { ...NUM_SX, minWidth: 80 },
  },
  { label: RL_RUNS_COPY.columns.status, sx: { width: 90, minWidth: 90 } },
];

// The Overview locked-version card's RL training row.
export const RL_ROW_COPY = {
  open: "Open RL training",
  notLocked: "Lock versions first, so rewards stay comparable.",
  openOn: (label) => `Open on ${label}`,
  stale: "lock is stale",
  runs: (count) => `${count.toLocaleString()} run${count === 1 ? "" : "s"}`,
  // When rl-access says unavailable without a reason.
  unavailable: "RL training isn't available for this environment.",
  loadError: "Couldn't load RL training.",
  // Why RL stays disabled until the build is ready; short enough for one tooltip line.
  building: "Environment is still being built…",
  needsInput: "The build is waiting for input.",
  buildStopped: "The build stopped before it finished.",
};

// Opens How grading works, from the Training runs tab bar.
export const RL_HELP_PARAM = "rlHelp";

// The Training runs help drawers.
export const RL_HELP_COPY = {
  close: "Close",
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
    // Per sample: the grade, why, the reward and what goes with it.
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
    loadError: "Couldn't load how grading works",
  },
  locks: {
    title: "Earlier locks",
    subtitle: "Their runs stopped at unlock. Scores stay.",
    line: (text) => `Earlier locks · ${text}`,
    link: "See earlier locks",
    range: (from, to) => (to ? `${from} – ${to}` : from),
    split: (train, test) =>
      `Train ${train.toLocaleString()} · Test ${test.toLocaleString()}`,
    empty: "No earlier locks. A lock shows here once you unlock it.",
    noRuns: "No runs on this lock.",
    runsError: "Couldn't load this lock's runs.",
    loadError: "Couldn't load earlier locks",
    lineError: "Couldn't load earlier locks.",
  },
};

// the year shows only when it isn't this year
const shortDay = (iso) => {
  if (!iso) return null;
  const at = new Date(iso);
  return format(
    at,
    at.getFullYear() === new Date().getFullYear() ? "MMM d" : "MMM d, yyyy",
  );
};
// "Nov 20 – Dec 1": the days a lock held.
export const lockDays = (lock) =>
  RL_HELP_COPY.locks.range(shortDay(lock.lockedAt), shortDay(lock.unlockedAt));
// "2026.11.2 Nov 20 – Dec 1", for the Training runs line.
export const lockSpan = (lock) => `${lock.label} ${lockDays(lock)}`;

const LABEL_CHAR_WIDTH = 6;
const LABEL_GAP = 8;
export const labelledPoints = (labels, spacing) => {
  const last = labels.length - 1;
  const longest = Math.max(...labels.map((label) => label.length));
  const room = longest * LABEL_CHAR_WIDTH * 1.5 + LABEL_GAP;
  const every = Math.max(1, Math.ceil(room / spacing));
  return labels
    .map((_, index) => index)
    .filter(
      (index) =>
        index === 0 ||
        index === last ||
        (index % every === 0 && last - index >= every),
    );
};

// The run view, opened in place from a Training runs row with ?rlRun=<id>.
export const RL_RUN_PARAM = "rlRun";

export const plural = (count, one) =>
  `${count.toLocaleString()} ${one}${count === 1 ? "" : "s"}`;

export const RL_RUN_VIEW_COPY = {
  crumb: "Training runs",
  back: "Back to training runs",
  loadError: "Couldn't load this run",
  // The environment and the lock the run trained on, the split and the kind; the status
  // badge follows.
  subtitle: (envName, lockLabel, kind) =>
    [[envName, lockLabel].filter(Boolean).join(" "), "train", kind]
      .filter(Boolean)
      .join(" · "),
  // The API says "finished"; the design reads Done.
  state: { finished: "done" },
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
    columns: {
      scenario: "Scenario",
      passed: "Passed",
      notScored: "Not scored",
      last20: "Last 20",
      failure: "Most common failure",
    },
    last20: "Last 20 attempts",
    missed: (count) => `${count.toLocaleString()}×`,
    missedTip: (count) =>
      `Missed in ${count.toLocaleString()} scored attempt${count === 1 ? "" : "s"}`,
    empty:
      "No attempts in this run yet. Each scenario shows here once your trainer plays it.",
    loadError: "Couldn't load scenarios",
  },
  rules: {
    columns: { rule: "Pass rule", rate: "Pass rate", checked: "Passed" },
    kinds: { code: "Code", judge: "Judge" },
    failure: (sentence) => `Most common failure: ${sentence}`,
    empty:
      "No scored attempts yet. Pass rules show here once an attempt is graded.",
    loadError: "Couldn't load pass rules",
  },
  attempts: {
    filters: [
      { id: "all", label: "All" },
      { id: "passed", label: "Passed" },
      { id: "failed", label: "Failed" },
      { id: "not_scored", label: "Not scored" },
    ],
    count: (count) => plural(count, "attempt"),
    columns: {
      number: "#",
      round: "Round",
      scenario: "Scenario",
      result: "Result",
      status: "Status",
      steps: "Steps",
      credits: "Credits",
    },
    // attempts/ status; anything else shows as sent.
    statuses: {
      complete: "Complete",
      step_limit: "Step limit",
      grading_error: "Grading error",
      cancelled: "Cancelled",
      running: "Running",
      not_started: "Not started",
    },
    results: {
      passed: "Passed",
      failed: "Failed",
      not_scored: "Not scored",
      cancelled: "Cancelled",
      running: "Running",
    },
    // not_scored_reason codes; anything else (a trainer's cancel reason) shows as sent.
    reasons: {
      grading_error: "Could not be graded",
      cancelled: "Cancelled",
    },
    open: (name) => `Open attempt on ${name}`,
    empty:
      "No attempts in this run yet. They show here as your trainer sends them.",
    emptyFiltered: "No attempts match this filter.",
    loadError: "Couldn't load attempts",
  },
  logs: {
    columns: {
      scenario: "Scenario",
      result: "Result",
      errors: "Errors",
      finished: "Finished",
    },
    open: (name) => `Open the log of ${name}`,
    empty: "No logs yet. Each attempt's log shows here once it starts.",
    loadError: "Couldn't load logs",
  },
};

// Attempts sent with no training_run label have no name: the Untagged row.
export const runTitle = (run) => run.name ?? RL_RUNS_COPY.untagged;

export const runDetail = ({ kind, trains, rewardVersions }) => {
  if (kind === "untagged") return RL_RUNS_COPY.untaggedDetail;
  const versions =
    rewardVersions.length > 0 && RL_RUNS_COPY.rewardVersions(rewardVersions);
  return [RL_RUNS_COPY.kinds[trains], versions].filter(Boolean).join(" · ");
};

// The attempt drawer, opened from an Attempts row.
export const RL_ATTEMPT_COPY = {
  // The row's round and checkpoint, then its number in the run.
  subtitle: (attempt) =>
    [
      attempt.round != null && `Round ${attempt.round}`,
      attempt.checkpoint,
      attempt.number != null && `Attempt ${attempt.number}`,
    ]
      .filter(Boolean)
      .join(" · "),
  close: "Close",
  tabs: { replay: "Replay", logs: "Logs" },
  results: RL_RUN_VIEW_COPY.attempts.results,
  reasons: RL_RUN_VIEW_COPY.attempts.reasons,
  rules: "Pass rules",
  met: "Met",
  notMet: "Not met",
  notChecked: "Not checked",
  steps: { number: "#", who: "Who", step: "Step" },
  who: { customer: "Customer", agent: "Agent", tool: "Tool" },
  noReplay: "No replay for this attempt yet.",
  noLog: "No log for this attempt.",
  noReason: "No reason was sent.",
  logStep: "Attempt log",
  truncated: "This log was cut short.",
  toolCallsOnly: "This log lists tool calls.",
  seeConversation: "See the conversation in",
  loadError: "Couldn't load this attempt",
};

// Compare training runs, opened in place with ?rlCompare=<id>,<id>.
export const RL_COMPARE_PARAM = "rlCompare";
export const RL_COMPARE_LOCK_PARAM = "rlLock";
// compare/ refuses more runs than this (compare_invalid).
export const RL_COMPARE_MAX = 5;

export const RL_COMPARE_COPY = {
  back: "Back to training runs",
  title: "Compare training runs",
  subtitle: (kind, scenarios) =>
    [kind, plural(scenarios, "scenario")].filter(Boolean).join(" · "),
  baseline: "baseline",
  addRun: "Add run",
  full: RL_RUNS_COPY.compareMax,
  noMoreRuns: "No other runs of this kind",
  remove: "Remove from this comparison",
  removeRun: (name) => `Remove ${name}`,
  scores: { training: "Training score", heldOut: "Held-out score" },
  // The headline compares one score, baseline to latest, and says on which.
  uncalled: {
    too_few_scored: RL_RUNS_COPY.heldOut.notEnough,
    change_too_small: "too small to tell",
    reward_versions_differ: "not comparable",
  },
  rewardVersions: RL_RUNS_COPY.rewardVersions,
  rewardVersionsDiffer:
    "Some of these scores come from different reward versions, so they aren't directly comparable.",
  notScored: RL_RUNS_COPY.heldOut.notScored,
  // compare/'s call, as one line above the scores: held-out's when that is the basis,
  // else training's.
  verdicts: {
    heldOut: {
      improved: "Better on held-out scenarios",
      worse: "Worse on held-out scenarios",
      too_few_scored: "Not enough held-out scores to tell",
      change_too_small: "Held-out score change is too small to tell",
      reward_versions_differ: "Held-out scores can't be compared",
    },
    training: {
      improved: "Better on training scenarios",
      worse: "Worse on training scenarios",
      too_few_scored: "Not enough training scores to tell",
      change_too_small: "Training score change is too small to tell",
      reward_versions_differ: "Training scores can't be compared",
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
  loadError: "Couldn't load this comparison",
  tooMany: `You can compare 2 to ${RL_COMPARE_MAX} runs`,
};

export const oldestFirst = (runs) =>
  [...runs].sort((a, b) =>
    (a.startedAt ?? "").localeCompare(b.startedAt ?? ""),
  );

// "?rlCompare=a,b" as ids; fewer than two is no comparison.
export const compareIds = (value) => {
  const ids = [...new Set((value ?? "").split(",").filter(Boolean))];
  return ids.length >= 2 ? ids : null;
};

// A tool's output is any JSON (a plain string on older attempts); text shows as sent.
export const toolOutput = (output) =>
  output == null || typeof output === "string"
    ? output ?? ""
    : JSON.stringify(output);

// An RL error body is {error, message, retryable}, spread onto the interceptor's error with
// statusCode; only a server's answer has one, so a network failure shows no detail.
export const rlErrorDetail = (error) =>
  (error?.statusCode && error.message) || undefined;
