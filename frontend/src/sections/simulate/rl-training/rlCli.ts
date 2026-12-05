/*
  Every terminal command the RL journey shows, by step, with an honest status:
  - works:   in futureagi-cli 0.3.1 or a released SDK; the user can run it now;
  - review:  in an open PR, not released (the trainer SDK fi.alk.trainer, the
             RL web addresses);
  - planned: no code anywhere (every `fagi rl …` command, `fagi sim run --split`).

  `fill` puts this environment's ID, its default suite version and the picked
  scenario keys into the commands; anything it doesn't know stays a visible
  placeholder rather than a wrong value.
*/
import type { RlStageId } from "./rlTraining.constants";

export type CliStatus = "works" | "review" | "planned";

export interface CliCommand {
  id: string;
  step: RlStageId;
  cmd: string;
  note?: string;
  status: CliStatus;
}

export interface CliValues {
  envId: string;
  suiteVersionId?: string | null;
  scenarioKey?: string | null;
  examKeys?: string[] | null;
  agentVersion?: string | null;
  rlBase?: string | null;
}

export const CLI_STATUS_LABEL: Record<CliStatus, string> = {
  works: "Works today",
  review: "In review",
  planned: "Planned",
};

// The command names futureagi-cli 0.3.1 ships. A "works" command starts with one of them.
export const CLI_031_COMMANDS = Object.freeze([
  "npm install -g @future-agi/cli",
  "fagi auth",
  "fagi sim env",
  "fagi sim scenarios",
  "fagi sim suites",
  "fagi sim run",
  "fagi sim runs",
  "fagi sim verify",
  "fagi epoch",
  "fagi api",
  "MCP tool",
  "pip install",
]);

export const RL_COMMANDS: readonly CliCommand[] = Object.freeze([
  // 1. Bring your agent
  { id: "env-tools", step: "agent", cmd: "fagi sim env show ENV_ID --section tools -o jsonl", note: "The tools your agent will be given", status: "works" },
  { id: "env-versions", step: "agent", cmd: "fagi sim env versions list ENV_ID --json", note: "Agent versions and which can run", status: "works" },
  {
    id: "agent-secret",
    step: "agent",
    cmd: "fagi sim env agent secrets set ENV_ID NAME --from-file ./file --wait",
    note: "Give the agent a secret it needs",
    status: "works",
  },
  {
    id: "sdk-tools",
    step: "agent",
    cmd: 'alk.trainer.episode(ENV_ID, task=t).tools(format="openai")',
    note: "The same tools, as your agent will get them",
    status: "review",
  },

  // 2. Try a task
  { id: "scen-list", step: "try", cmd: "fagi sim scenarios list --env ENV_ID --search refund", status: "works" },
  { id: "scen-show", step: "try", cmd: "fagi sim scenarios show --env ENV_ID SCENARIO_KEY --json", status: "works" },
  { id: "suites", step: "try", cmd: "fagi sim suites list --env ENV_ID -o jsonl", note: "Gives SUITE_VERSION_ID", status: "works" },
  {
    id: "try-dry",
    step: "try",
    cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID --scenario SCENARIO_KEY --trials 1 --dry-run",
    note: "Preview, free",
    status: "works",
  },
  { id: "try-run", step: "try", cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID --scenario SCENARIO_KEY --trials 1 --yes --wait", status: "works" },
  {
    id: "try-read",
    step: "try",
    cmd: "fagi sim runs results RUN_ID\nfagi sim runs trial show RUN_ID CALL_ID --include checks,tools",
    note: "Each check and tool call of the try",
    status: "works",
  },
  { id: "try-sdk", step: "try", cmd: "with alk.trainer.episode(ENV_ID, task=t) as ep: ...; ep.finish()", status: "review" },
  { id: "try-rl", step: "try", cmd: "fagi rl try --env ENV_ID --task SCENARIO_KEY --model stock", status: "planned" },

  // 3. Split and lock
  {
    id: "coverage",
    step: "split",
    cmd: "fagi sim scenarios coverage --env ENV_ID --row-axis disposition --col-axis task --json",
    note: "How scenarios spread across tasks",
    status: "works",
  },
  { id: "by-goal", step: "split", cmd: "fagi sim scenarios list --env ENV_ID --group-by goal", status: "works" },
  {
    id: "mcp-lock",
    step: "split",
    cmd: "MCP tool lock_environment_versions",
    note: "From Claude Code, Cursor or any MCP client connected to Future AGI",
    status: "works",
  },
  {
    id: "lock-split",
    step: "split",
    cmd: 'curl "$FI_HOST/simulate/api/harness-environments/ENV_ID/versions/lock-split/"',
    note: "Each scenario's set before locking (PR 5556)",
    status: "review",
  },
  { id: "rl-split", step: "split", cmd: "fagi rl split --env ENV_ID\nfagi rl lock --env ENV_ID", status: "planned" },
  { id: "run-split-train", step: "split", cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID --split train", status: "planned" },

  // 4. How grading works
  {
    id: "trial-checks",
    step: "grading",
    cmd: "fagi sim runs trial show RUN_ID CALL_ID --include checks --json",
    note: "Each check of one attempt, with its result",
    status: "works",
  },
  {
    id: "result-fields",
    step: "grading",
    cmd: "result.reward, result.usable, result.sub_goals, result.grading_code, result.grading_detail, result.reward_definition",
    status: "review",
  },
  { id: "rl-explain", step: "grading", cmd: "fagi rl explain ATTEMPT_ID", status: "planned" },
  {
    id: "rl-reward-set",
    step: "grading",
    cmd: "fagi rl reward test --env ENV_ID --file reward.py --attempts 20\nfagi rl reward set --env ENV_ID --file reward.py",
    note: "Score your reward on recent attempts, then save it as a new version",
    status: "planned",
  },
  {
    id: "rl-reward-sdk",
    step: "grading",
    cmd: "result.reward          # your reward\nresult.strict_reward   # always sent\nresult.parts           # each pass rule: held / failed / None\nresult.reward_version  # which reward graded it",
    note: "What your trainer reads once a reward is saved",
    status: "planned",
  },

  // 5. Get ready to train
  { id: "auth", step: "ready", cmd: "npm install -g @future-agi/cli && fagi auth login\nfagi auth status", status: "works" },
  {
    id: "baseline",
    step: "ready",
    cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID EXAM_SCENARIOS --yes --wait",
    note: "The baseline, with the exam's scenario keys. The run is not tagged \"test split\"",
    status: "works",
  },
  { id: "check-key", step: "ready", cmd: 'curl "$FI_RL/check_key?env_name=ENV_ID" -H "X-API-Key: …" -H "X-Secret-Key: …"', status: "review" },
  { id: "rl-keys", step: "ready", cmd: "fagi rl keys create --env ENV_ID\nfagi rl check-key --env ENV_ID", status: "planned" },
  { id: "run-split-test", step: "ready", cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID --split test", status: "planned" },

  // 6. Train
  { id: "train-install", step: "train", cmd: "npm install -g @future-agi/cli", status: "works" },
  { id: "train-login", step: "train", cmd: "fagi auth login", status: "works" },
  { id: "train-status", step: "train", cmd: "fagi auth status", status: "works" },
  { id: "train-env", step: "train", cmd: "fagi sim env show ENV_ID", note: "The environment your trainer will open", status: "works" },
  { id: "train-scen", step: "train", cmd: "fagi sim scenarios list --env ENV_ID", note: "The tasks (practice and exam together today)", status: "works" },
  { id: "train-runs", step: "train", cmd: "fagi sim runs list --env ENV_ID", note: "Tries, baselines and exams you ran from the app", status: "works" },
  { id: "train-check", step: "train", cmd: "fagi rl check-key --env ENV_ID", status: "planned" },
  { id: "train-tasks", step: "train", cmd: "fagi rl tasks --env ENV_ID --split train", status: "planned" },
  { id: "train-follow", step: "train", cmd: "fagi rl attempts --env ENV_ID --follow", status: "planned" },
  { id: "train-exam", step: "train", cmd: "fagi rl exam --env ENV_ID --model-url https://your-model-server.example.com/v1", status: "planned" },

  // 7. Report back
  { id: "otel", step: "report", cmd: "pip install fi-instrumentation-otel", note: "Training numbers into an Observe project", status: "works" },

  // 8. Results
  { id: "res-runs", step: "results", cmd: "fagi sim runs list --env ENV_ID", note: "Tries, baselines, exams", status: "works" },
  { id: "res-failed", step: "results", cmd: "fagi sim runs results RUN_ID --status failed,error", status: "works" },
  { id: "res-record", step: "results", cmd: "alk.trainer.session_record(session_id)", note: "One past attempt", status: "review" },
  { id: "res-sessions", step: "results", cmd: 'curl "$FI_RL/sessions?env_name=ENV_ID"', status: "review" },
  { id: "res-follow", step: "results", cmd: "fagi rl attempts --env ENV_ID --follow", status: "planned" },

  // 9. Exam and ship
  {
    id: "exam-secret",
    step: "exam",
    cmd: "fagi sim env agent secrets set ENV_ID MODEL_BASE_URL --from-file ./url.txt --wait",
    note: "Point the agent at the trained model; the variable name is the agent's own",
    status: "works",
  },
  {
    id: "exam-run",
    step: "exam",
    cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID --agent-version AGENT_VERSION EXAM_SCENARIOS --yes --wait --fail-under 0.5",
    note: "With the exam keys filled in. Not tagged \"test split\"",
    status: "works",
  },
  {
    id: "exam-compare",
    step: "exam",
    cmd: "fagi sim runs compare <run ID printed by fagi sim run> --env ENV_ID --against <baseline run ID printed by fagi sim run> --fail-on-regression",
    note: "compare takes the run ID that fagi sim run prints, not the ID in the runs list",
    status: "works",
  },
  {
    id: "exam-verify",
    step: "exam",
    cmd: "fagi sim verify --env ENV_ID --agent-version AGENT_VERSION --yes --wait",
    // Assumption (plan v2): verify's held-back cases are a different set from this lock's exam tasks until the backend owner says otherwise.
    note: "Runs the environment's held-back cases: a different set from this lock's exam tasks",
    status: "works",
  },
  { id: "exam-split", step: "exam", cmd: "fagi sim run --env ENV_ID --suite SUITE_VERSION_ID --split test", status: "planned" },
  { id: "exam-rl", step: "exam", cmd: "fagi rl exam --env ENV_ID --model-url https://your-model-server.example.com/v1", status: "planned" },
]);

export function fill(cmd: string, v: CliValues): string {
  const exam = v.examKeys?.length
    ? v.examKeys.map((k) => `--scenario ${k}`).join(" ")
    : "--scenario K1 --scenario K2 …";
  return cmd
    .replace(/ENV_ID/g, v.envId)
    .replace(/SUITE_VERSION_ID/g, v.suiteVersionId || "SUITE_VERSION_ID")
    .replace(/SCENARIO_KEY/g, v.scenarioKey || "SCENARIO_KEY")
    .replace(/AGENT_VERSION/g, v.agentVersion || "AV")
    .replace(/EXAM_SCENARIOS/g, exam);
}

const ORDER: CliStatus[] = ["works", "review", "planned"];

// A step's commands, filled, grouped Works today → In review → Planned.
export function commandsFor(step: RlStageId, v: CliValues) {
  return ORDER.map((status) => ({
    status,
    commands: RL_COMMANDS.filter((c) => c.step === step && c.status === status).map((c) => ({ ...c, cmd: fill(c.cmd, v) })),
  })).filter((g) => g.commands.length);
}
