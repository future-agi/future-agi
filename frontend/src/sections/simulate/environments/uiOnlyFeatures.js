// Every part of the environment pages that is design without an API yet,
// with what the backend needs to wire it. UiOnlyFlag shows the ask in its
// tooltip; the backend asks list is generated from here.
export const UI_ONLY_FEATURES = Object.freeze({
  // RL training, one entry per sample element, each with its own ask.
  rlTryStockModel: {
    label: "Try with a stock model",
    ask: "the RL web addresses plus a built-in player that plays one task with a named stock model in a private copy, and its credit price",
  },
  rlTryMyModel: {
    label: "Try with my model",
    ask: "a one-task, one-repeat model-only run (POST rl/v1/runs, PR 5155) that sends the agent's model calls to the customer's address",
  },
  rlSplitPreview: {
    label: "Split before locking",
    ask: "each scenario's proposed set before a lock and a way to move one (versions/lock-split/ and lock-split/choose/, PR 5556)",
  },
  rlTrainerKey: {
    label: "Trainer key",
    ask: "trainer-only keys made per environment and a free key check (PR 5156, 5556), listed on the Keys page as type Trainer",
    note: "Sample: no trainer key is made, and the values shown are not real.",
  },
  rlAttempts: {
    label: "Practice attempts",
    ask: "RL attempt records per environment with grade, pass rules, reason and credits (rl-access/ and sessions, PR 5556)",
  },
  rlRunTag: {
    label: "Run name and round",
    ask: "a training run name and round number on each attempt (SDK run=, step=; X-Training-Run and X-Training-Step headers)",
  },
  rlCostEstimate: {
    label: "Training cost estimate",
    ask: "credits per attempt for this environment and the workspace balance, before training",
  },
  rlReward: {
    label: "Reward designer",
    ask: "saving reward definitions per environment as versions (by pass rule weights, must-pass, cap and timing; custom Python, judge rubric or plain words with examples), running them inside the private copy, and sending reward, strict_reward, parts and reward_version with every attempt",
    note: "UI only: rewards are scored in this browser on sample attempts, and saving keeps them here.",
  },
  rlEndpointExam: {
    label: "Exam on a model address",
    ask: "an exam that scores a model address on the locked exam tasks with a reference agent loop, for the starting and the trained model",
  },
  needsInput: {
    label: "Needs input",
    ask: "setup gaps per environment with their answers",
  },
  runInMoreEnvironments: {
    label: "Run in more environments",
    ask: "starting one run across several environments as a group",
  },
  runEstimate: {
    label: "Run estimate",
    ask: "a credit estimate and conversation cap for a run before it starts",
  },
  toolFit: {
    label: "Tools the world can't answer",
    ask: "a check before a run for tools the agent calls that the environment can't answer, and a rebuild that adds them",
  },
  connectAgent: {
    label: "Connect an agent",
    ask: "an endpoint to attach or change the agent an environment tests",
  },
  syncAgent: {
    label: "Sync agent",
    ask: "re-reading an agent's source and reporting what changed",
  },
  toolFidelity: {
    label: "Tool fidelity",
    ask: "a per-tool Fixed, Recorded, Simulated or Live setting",
  },
  toolFaults: {
    label: "Tool faults",
    ask: "per-tool fault injection settings",
  },
  mcpTools: {
    label: "MCP tools",
    ask: "adding, refreshing and removing tools from MCP servers",
  },
  compareRuns: {
    label: "Compare runs",
    ask: "a run comparison endpoint that pairs scenarios, flips and eval scores across runs",
    note: "UI only: the numbers are real, but the comparison is put together in the browser from each run's calls, not by the API.",
  },
  analyticsViews: {
    label: "Analytics views and layout",
    ask: "saving analytics views and widget layouts",
    note: "UI only: layout changes last until you reload. Views can't be saved yet.",
  },
  scenarioBatches: {
    label: "Scenario batches",
    ask: "who added which scenarios, how and when (batches with an author)",
  },
  scenarioChecks: {
    label: "Scenario checks",
    ask: "the checks that prove each scenario, with their code",
  },
  contractEdits: {
    label: "Contract edits",
    ask: "editing rules, use cases and argument limits",
  },
  actors: {
    label: "Actors",
    ask: "actors per environment with create, edit and remove",
  },
  mustPass: { label: "Must-pass", ask: "a must-pass flag per scenario" },
  scenarioStates: {
    label: "Scenario states",
    ask: "scenario states (valid, re-check, outdated, stale, archived) with re-prove and archive",
  },
  evalRequired: {
    label: "Required evaluation",
    ask: "a required flag per evaluation",
  },
  evalHistory: {
    label: "Evaluation history",
    ask: "a change log per evaluation (added, edited, removed, with dates)",
  },
  runBaseline: { label: "Baseline run", ask: "a baseline run per environment" },
  chooseWinner: {
    label: "Choose winner",
    ask: "saving a chosen winner run with its weights",
  },
  deleteRun: { label: "Delete run", ask: "deleting a run" },
  shareRun: {
    label: "Share run",
    ask: "read-only share links and a PDF for a run",
  },
  rerunSnapshot: {
    label: "Re-run exact snapshot",
    ask: "re-running a run on its pinned scenario versions, environment version and seed",
  },
  regradeRun: {
    label: "Re-grade run",
    ask: "re-grading a finished run's stored calls after a grader changed, with its credit cost",
  },
  runEvalsOnCalls: {
    label: "Run evals on selected calls",
    ask: "grading chosen calls of a run with chosen evaluations, without new calls",
  },
  deleteEvalColumn: {
    label: "Delete eval column",
    ask: "removing one evaluation's results from a run",
  },
  environmentSources: {
    label: "Environment files",
    ask: "per-file state (reading, rows rejected, can't read, not supported), the parsed table or text preview with rejected rows, per-column personal data handling, tool, actor and scenario proposals cited to the file, and whether a Knowledge base file changed since it was added; in the draft review, each change's cited file with its name and the spot as people read it (used[].name, used[].place), and each failed change's file name and fix (source_name, fix: supply the records or attach a file)",
    note: "UI only: files are read from sample data and nothing reaches the environment.",
  },
  environmentSettings: {
    label: "Environment settings",
    ask: "editing simulation defaults, egress, environment variables and the simulated user's model",
  },
  designReview: {
    label: "Review the design",
    ask: "a design job endpoint (see #3612) that reads the description and attached files, returns the proposed records, tools, rules, people and scenarios with their sources and open questions, saves the draft, and starts the build on approval",
    note: "UI only: the design is proposed in this browser from sample rules. Nothing is sent, and approving runs a sample build.",
  },
  designBuild: {
    label: "Build an approved design",
    ask: "the design job's approve and build (see #3612): approving creates the draft environment and starts the cloud build, polled for its stages (records and data, tool handlers, rules and checks, scenarios) and its validation checks with what failed; the built draft's review and Save as v1 through the drafts API; a suggested_name on the design job",
    note: 'UI only: the environment is this browser\'s design draft, built on a timer, and a records file named with "broken" fails a check. Review changes lists what the build made and Save keeps v1 here. Nothing is built or saved.',
  },
  designDocuments: {
    label: "File uploads",
    ask: "the design documents upload (see #3612) wired here: one request per file with its progress, answered with the stored document's id, and refused as too large, unsupported or a repeated name",
    note: "UI only: uploads are simulated in this browser. Nothing is sent.",
  },
  environmentFiles: {
    label: "Files and what to test on build forms",
    ask: "build requests that accept attached files (with a personal-data choice) and a line saying what the environment should test, read into the design before the build",
    note: "UI only: the files and the test line stay in this form. The build doesn't receive them yet.",
  },
});
