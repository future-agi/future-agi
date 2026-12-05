/*
  The code step 6 shows: the moment the user moves from this page to their
  terminal. Tabs in the plan's order: CLI (its first commands work today), the
  Python SDK, any trainer that speaks the open protocol (ORS), a coding agent.

  The two Python loops were checked against examples/rl_reference_trainer.py
  and fi/alk/trainer.py at the merge of kit PR 478 (792ca50): tasks() returns
  task handles; episode() is a context manager; call() and say() return a
  ToolResult (ok, output, error, finished) whose output is parsed JSON or
  text, not a chat message, so the agent formats its own history; finish()
  returns an EpisodeResult whose `usable` says whether it carries a label;
  ActionAmbiguous is raised for a write that may or may not have landed;
  CapacityFull (429) and a starting sandbox (503) are waited out inside the
  SDK, so the loop catches neither. For the model-only loop the SDK only
  passes the server's answer through: the field names (episode_id, finished,
  reward, policy_calls) and the run states (completed, failed, canceled) are
  read from backend PR 5155's rl_runs service, not from the kit.

  Keys: the code shows the secret masked and copies the value it shows (CodeBlock's
  copyText); in the preview the values are the not-real sample text.
*/
import { commandsFor } from "./rlCli";
import { RL_LIMITS, type RlRoute } from "./rlTraining.constants";
import type { CliStatus } from "./rlCli";

export type HandoffTabId = "cli" | "python" | "ors" | "agent";

export interface HandoffStep {
  title: string;
  body: string;
  code: string;
  // What the copy button copies when it differs from what is shown.
  copy?: string;
  hint?: string;
  status: CliStatus;
}

export interface HandoffInput {
  envId: string;
  envName: string;
  route: RlRoute | null;
  apiKey: string | null;
  secretKey: string | null;
  host: string;
  suiteVersionId?: string | null;
}

export interface HandoffTab {
  id: HandoffTabId;
  label: string;
  status: CliStatus;
  intro?: string;
}

export const HANDOFF_TABS: readonly HandoffTab[] = Object.freeze([
  { id: "cli", label: "CLI", status: "works" },
  { id: "python", label: "Python SDK", status: "review" },
  {
    id: "ors",
    label: "Another trainer (open protocol)",
    status: "review",
    intro: "ORS is an open standard that trainers use to talk to practice environments. Point any ORS client at this address with your trainer key.",
  },
  { id: "agent", label: "Coding agent", status: "review", intro: "Paste this into Claude Code, Cursor or Codex in your trainer's repo." },
]);

export const CLI_BRIDGE =
  "The practice loop itself runs inside your trainer, with the Python SDK or any trainer that speaks the open protocol. The CLI is for setup, watching and the exam.";

const PLACEHOLDER_KEY = "<your trainer key>";
const PLACEHOLDER_SECRET = "<your trainer secret>";

export function rlBaseUrl(host: string) {
  return `${host.replace(/\/$/, "")}/simulate/api/rl/v1`;
}

export function maskSecret(secret: string) {
  return secret.length <= 8 ? "••••••••" : `${secret.slice(0, 4)}${"•".repeat(12)}${secret.slice(-4)}`;
}

function keyLines(input: HandoffInput, style: "export" | "curl") {
  const key = input.apiKey ?? PLACEHOLDER_KEY;
  const shown = input.secretKey ? maskSecret(input.secretKey) : PLACEHOLDER_SECRET;
  const real = input.secretKey ?? PLACEHOLDER_SECRET;
  const make = (secret: string) =>
    style === "export"
      ? `export FI_API_KEY="${key}"\nexport FI_SECRET_KEY="${secret}"`
      : `export FI_RL="${rlBaseUrl(input.host)}"\nexport FI_API_KEY="${key}"\nexport FI_SECRET_KEY="${secret}"`;
  return { code: make(shown), copy: make(real) };
}

export function wholeAgentLoop(envId: string) {
  return `import fi.alk as alk   # reads FI_API_KEY and FI_SECRET_KEY

ENV = "${envId}"

for task in alk.trainer.tasks(ENV, split="train"):          # practice tasks only
    try:
        with alk.trainer.episode(ENV, task=task) as episode:
            history = [{"role": "user", "content": episode.prompt()}]
            tools = episode.tools(format="openai")          # this environment's tools
            for _ in range(MAX_TURNS):
                action = my_agent(history, tools)           # your agent and its model
                if action.tool:
                    out = episode.call(action.tool, **action.args)   # out.ok, out.output, out.error
                else:
                    out = episode.say(action.text)          # talk to the simulated customer
                history.append(my_message(action, out))     # out.output is data, not a chat message
                if out.finished:                            # the customer left; the grade is decided
                    break
            result = episode.finish()                       # graded here
    except alk.trainer.ActionAmbiguous:
        continue                                            # a write may or may not have landed: never guess a grade
    if result.usable:                                       # skip "Not scored"; it is not a fail
        my_trainer.learn(task, result.reward, result.sub_goals)
# All 20 copies busy (429) or a copy starting (503): the SDK waits and retries by itself.`;
}

export function modelOnlyLoop(envId: string) {
  return `import time
import fi.alk as alk

ENV = "${envId}"

run = alk.trainer.start_run(
    ENV,
    policy_base_url="https://your-model-server.example.com/v1",   # public https, OpenAI chat format
    policy_api_key="<key for your model server>",
    trials=4,                                                     # 1 to 20 attempts per task
)

seen = set()
while True:
    status = alk.trainer.run_episodes(run["run_id"])
    for ep in status["episodes"]:
        if not ep["finished"] or ep["episode_id"] in seen:
            continue
        seen.add(ep["episode_id"])
        if ep["reward"] is not None:                              # None means "Not scored"
            my_trainer.learn(ep["policy_calls"], ep["reward"])    # match calls by X-FI-Episode-Id
    if status["state"] in ("completed", "failed", "canceled"):
        break
    time.sleep(10)`;
}

export const EPISODE_HEADER_NOTE =
  "Each call to your model server carries the header X-FI-Episode-Id. Use it to join your model's token records to the grade.";

export function handoffSteps(tab: HandoffTabId, input: HandoffInput): HandoffStep[] {
  switch (tab) {
    case "cli": {
      const groups = commandsFor("train", { envId: input.envId, suiteVersionId: input.suiteVersionId });
      return groups.flatMap((g) =>
        g.commands.map((c) => ({ title: c.note ?? c.cmd, body: "", code: c.cmd, status: c.status })),
      );
    }
    case "python": {
      const keys = keyLines(input, "export");
      const loop = input.route === "model_only" ? modelOnlyLoop(input.envId) : wholeAgentLoop(input.envId);
      return [
        {
          title: "Install the trainer SDK",
          body: "Works with any trainer: verl, TRL, OpenRLHF, SkyRL or your own loop.",
          code: "pip install agent-learning-kit",
          status: "review",
        },
        {
          title: "Set your trainer key",
          body: "The key only works for RL training on this environment.",
          code: keys.code,
          copy: keys.copy,
          status: "review",
        },
        {
          title: "Add the practice loop to your trainer",
          body:
            input.route === "model_only"
              ? "We play every practice task with your agent; your model server answers its questions; you get each attempt's grade back."
              : "Your agent works each practice task; you get the grade and each pass rule's result back.",
          code: loop,
          hint: input.route === "model_only" ? EPISODE_HEADER_NOTE : `Up to ${RL_LIMITS.liveSandboxes} attempts run at once.`,
          status: "review",
        },
      ];
    }
    case "ors": {
      const keys = keyLines(input, "curl");
      const auth = '-H "X-API-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" -H "Content-Type: application/json"';
      return [
        {
          title: "Point your client at this environment",
          body: "Your client needs the address and two headers.",
          code: keys.code,
          copy: keys.copy,
          status: "review",
        },
        {
          title: "List the practice tasks",
          body: "Exam tasks are refused here, so your trainer never sees them.",
          code: `curl -X POST "$FI_RL/${input.envId}/tasks" ${auth} \\\n  -d '{"split": "train"}'`,
          status: "review",
        },
        {
          title: "Open a session, then play and finish an attempt",
          body: `A new private copy answers 'starting' (503) for up to ${RL_LIMITS.startMinutes} minutes. Wait and call again. The last call's output carries the grade: 1, 0 or null for "Not scored".`,
          code: `curl -X POST "$FI_RL/create_session" ${auth} -H "X-Deployment: ${input.envId}"\n# then, with -H "X-Session-ID: <id>":\n#   POST $FI_RL/create   {"env_name": "${input.envId}", "split": "train", "index": 0}\n#   GET  $FI_RL/${input.envId}/tools?format=openai\n#   POST $FI_RL/${input.envId}/call   {"name": "<tool>", "input": {...}}`,
          status: "review",
        },
      ];
    }
    case "agent":
    default:
      return [
        {
          title: "Prompt",
          body: "Your coding agent reads your trainer and wires it to this environment.",
          code: `Connect my RL trainer to the Future AGI environment "${input.envId}".

- Install agent-learning-kit and use fi.alk.trainer (keys come from FI_API_KEY and FI_SECRET_KEY).
- Way to connect: ${input.route === "model_only" ? "Future AGI runs my agent and I host the model: start_run(ENV, policy_base_url=..., policy_api_key=...) and read run_episodes()" : 'my agent runs on my side: for each task in tasks(ENV, split="train"), open episode(ENV, task=...), let my agent act with episode.call() and episode.say(), then episode.finish()'}.
- Use the reward (1 or 0) as the training signal. Skip results that are not usable ("Not scored"); never treat them as 0.
- Keep result.sub_goals so I can add partial credit later.
- Catch ActionAmbiguous and skip that task. Don't add retries: the SDK already waits when the environment is busy or starting.
- Never ask for the test split. It is the exam, and it is refused (403).`,
          status: "review",
        },
      ];
  }
}
