/*
  What Run from code shows, built from the clients that exist today: the
  `fagi` CLI (`fagi sim run` / `fagi epoch`), the Python and TypeScript SDKs
  (`client.simulation`), and the MCP server's tools. Every command and method
  here is real.
*/

export type RunFromCodeTabId =
  | "cli"
  | "python"
  | "node"
  | "mcp"
  | "improve"
  | "rl_train";

export interface RunFromCodeStep {
  title: string;
  body: string;
  cmd: string;
  hint?: string;
}

export interface RunFromCodeBlock {
  title: string;
  code: string;
}

// useSdkUrls(): this install's API and trace collector, off Future AGI Cloud.
export interface SdkUrls {
  apiUrl: string;
  tracesUrl: string;
}

export interface RunFromCodeInput {
  envId: string;
  envName?: string;
  trials: number;
  epochs: boolean;
  // Null on Future AGI Cloud, where the SDKs' default API is right.
  sdkUrls?: SdkUrls | null;
  maxCredits?: number | null;
}

interface TabBase {
  id: RunFromCodeTabId;
  label: string;
  // The client and the first version that has these methods or commands.
  needs?: string;
  // An Epoch tab, shown only where Epochs are allowed.
  epoch?: boolean;
  // Its commands take a run's ID, so the tab says where to find one.
  usesRunId?: boolean;
}

// What a tab shows, by kind: code blocks, numbered command steps, or a prompt
// for a coding agent. The drawer switches on `kind`.
export type RunFromCodeTab = TabBase &
  (
    | {
        kind: "blocks";
        blocks: (input: RunFromCodeInput) => RunFromCodeBlock[];
      }
    | {
        kind: "steps";
        intro?: string;
        steps: (input: RunFromCodeInput) => RunFromCodeStep[];
      }
    | { kind: "prompt"; prompt: (input: RunFromCodeInput) => string }
    | { kind: "rl_access" }
  );

// The SDK releases after these carry `client.simulation.environments.run` and
// `client.simulation.epochs`; the CLI needs this release or later. Both the
// Needs line and the install commands are built from these, so an install
// can't bring in an older release. Once those SDK releases ship, name each by
// its first release, as the CLI is.
const SDK_LAST_WITHOUT = Object.freeze({ python: "0.8.1", node: "0.3.1" });
const CLI_FIRST_WITH = "0.3.1";

export const CLIENT_NEEDS = Object.freeze({
  python: `the futureagi Python SDK release after ${SDK_LAST_WITHOUT.python}`,
  node: `the @future-agi/sdk release after ${SDK_LAST_WITHOUT.node}`,
  cli: `@future-agi/cli ${CLI_FIRST_WITH} or later`,
});

// Quoted, so the shell reads > as part of the version, not as a redirect.
const CLIENT_INSTALL = Object.freeze({
  python: `pip install --upgrade "futureagi>${SDK_LAST_WITHOUT.python}"`,
  node: `npm install "@future-agi/sdk@>${SDK_LAST_WITHOUT.node}"`,
  cli: `npm install -g "@future-agi/cli@>=${CLI_FIRST_WITH}"`,
});

const CLI_INSTALL_AND_SIGN_IN = `${CLIENT_INSTALL.cli} && fagi auth login`;

export const RUN_FROM_CODE_COPY = Object.freeze({
  title: "Run from code",
  subtitle:
    "The same run as Run simulation from Python or Node, and a run's failures for your coding agent.",
  envId: "Environment ID",
  copyEnvId: "Copy environment ID",
  copyPrompt: "Copy prompt",
  tabs: "Run from",
  needs: (what: string) => `Needs ${what}.`,
  runSection: "Preview, run and read the results",
  epochSection: "Start an Epoch on the run's failures",
  runId: "A run's ID is the last part of its page address here.",
  improveIntro: "The same Epoch as on the Epochs tab.",
  askAgent: "Ask your coding agent",
  mcpNote:
    "Results, failures, Epochs, and RL training tools (create_rl_run, list_rl_run_episodes) from your coding agent. Connect it once in",
  mcpLink: "Settings → MCP Server",
});

// The SDKs default to Future AGI Cloud: off it, the setup also names this
// install's API.
const baseUrlExport = (comment: string, sdkUrls?: SdkUrls | null) =>
  sdkUrls ? `\n${comment} export FI_BASE_URL="${sdkUrls.apiUrl}"` : "";

const pySetup = (sdkUrls?: SdkUrls | null) => `# ${CLIENT_INSTALL.python}
# export FI_API_KEY="your-api-key" FI_SECRET_KEY="your-secret-key"${baseUrlExport("#", sdkUrls)}
from fi import Client

client = Client()`;

const jsSetup = (sdkUrls?: SdkUrls | null) => `// ${CLIENT_INSTALL.node}
// export FI_API_KEY="your-api-key" FI_SECRET_KEY="your-secret-key"${baseUrlExport("//", sdkUrls)}
import { Client } from "@future-agi/sdk";

const client = new Client();`;

export function cliSteps({
  envId,
  trials,
  maxCredits,
}: RunFromCodeInput): RunFromCodeStep[] {
  const maxCreditsFlag =
    maxCredits != null ? ` --max-credits ${maxCredits}` : "";
  return [
    {
      title: "Install and sign in",
      body: "Once per machine. Sign in with an API key pair from Keys; in CI set FI_API_KEY and FI_SECRET_KEY instead.",
      cmd: CLI_INSTALL_AND_SIGN_IN,
    },
    {
      title: "Preview and estimate cost",
      body: "Prints what would run and the list-rate credit estimate from earlier runs of this environment. Nothing runs.",
      cmd: `fagi sim run --env ${envId} --suite <suite-version-id> --trials ${trials} --dry-run`,
      hint: `Find a suite version ID with: fagi sim suites list --env ${envId}`,
    },
    {
      title: "Run this environment",
      body:
        maxCredits != null
          ? "Runs every scenario in that suite version against the default agent and environment versions and stops admitting new calls at the credit limit."
          : "Runs every scenario in that suite version against the default agent and environment versions and prints the run's ID. Pass --max-credits N to cap a run at standard rates.",
      cmd: `fagi sim run --env ${envId} --suite <suite-version-id> --trials ${trials}${maxCreditsFlag} --wait`,
      hint:
        maxCredits != null
          ? "--max-credits cannot exceed the workspace maximum set in Settings → Usage Summary."
          : "Omit --max-credits to inherit the workspace maximum if one is configured.",
    },
    {
      title: "Read the results",
      body: "Pass rate, provisional or final credits used at standard rates, and any calls not started at the limit.",
      cmd: "fagi sim runs results <run-id>",
    },
  ];
}

export function pythonBlocks({
  envId,
  trials,
  epochs,
  sdkUrls,
  maxCredits,
}: RunFromCodeInput): RunFromCodeBlock[] {
  const maxCreditsArg = maxCredits != null ? `, max_credits=${maxCredits}` : "";
  const run = `${pySetup(sdkUrls)}

env_id = "${envId}"

plan = client.simulation.environments.run_plan(env_id)
print(plan.runnable, plan.warnings)  # whether it can start; nothing runs

started = client.simulation.environments.run(env_id, trials=${trials}${maxCreditsArg})
run_id = started.test_execution_id  # the run's ID, as on its page here

run = client.simulation.wait_for_run(started.job_id, test_execution_id=run_id)
print(run["execution_status"])  # completed, failed or cancelled

analytics = client.simulation.executions.analytics(run_id)
print(analytics.fail_rate_over_test_runs)`;
  const epoch = `options = client.simulation.epochs.launch_options(source_run_id=run_id)
targets = options.suggested.target_scenario_keys

# Only a run with failures has scenarios for an Epoch to fix.
if targets:
    epoch = client.simulation.epochs.launch(
        source_run_id=run_id,
        target_scenario_keys=targets,
        protected_scenario_keys=options.suggested.protected_scenario_keys,
        surfaces=options.defaults.surfaces,
        budget_credits=options.defaults.budget_credits,
        max_minutes=options.defaults.max_minutes,
    )
    # Follow it until it ends.
    print(client.simulation.epochs.get(epoch.id).state)`;
  return [
    { title: RUN_FROM_CODE_COPY.runSection, code: run },
    ...(epochs
      ? [{ title: RUN_FROM_CODE_COPY.epochSection, code: epoch }]
      : []),
  ];
}

export function nodeBlocks({
  envId,
  trials,
  epochs,
  sdkUrls,
  maxCredits,
}: RunFromCodeInput): RunFromCodeBlock[] {
  const maxCreditsLine =
    maxCredits != null ? `\n  max_credits: ${maxCredits},` : "";
  const run = `${jsSetup(sdkUrls)}

const envId = "${envId}";

// Whether it can start; nothing runs.
const plan = await client.simulation.environments.runPlan(envId);
console.log(plan.runnable, plan.warnings);

const started = await client.simulation.environments.run(envId, {
  trials: ${trials},${maxCreditsLine}
});
const runId = started.test_execution_id; // the run's ID, as on its page here

const run = await client.simulation.waitForRun(started.job_id, {
  testExecutionId: runId,
});
console.log(run.executionStatus); // completed, failed or cancelled

const analytics = await client.simulation.executions.analytics(runId);
console.log(analytics.fail_rate_over_test_runs);`;
  const epoch = `const options = await client.simulation.epochs.launchOptions({
  source_run_id: runId,
});
const targets = options.suggested.target_scenario_keys;

// Only a run with failures has scenarios for an Epoch to fix.
if (targets.length > 0) {
  const epoch = await client.simulation.epochs.launch({
    source_run_id: runId,
    target_scenario_keys: targets,
    protected_scenario_keys: options.suggested.protected_scenario_keys,
    surfaces: options.defaults.surfaces,
    budget_credits: options.defaults.budget_credits,
    max_minutes: options.defaults.max_minutes,
  });
  // Follow it until it ends.
  console.log((await client.simulation.epochs.get(epoch.id)).state);
}`;
  return [
    { title: RUN_FROM_CODE_COPY.runSection, code: run },
    ...(epochs
      ? [{ title: RUN_FROM_CODE_COPY.epochSection, code: epoch }]
      : []),
  ];
}

export function improveSteps({ envId }: RunFromCodeInput): RunFromCodeStep[] {
  return [
    {
      title: "Install and sign in",
      body: "Once per machine. Sign in with an API key pair from Keys; in CI set FI_API_KEY and FI_SECRET_KEY instead.",
      cmd: CLI_INSTALL_AND_SIGN_IN,
    },
    {
      title: "Start an Epoch",
      body: "From a run's failures: the cases to fix, the ones it must not break and what it may change, as the launch form suggests. A run with no failures has nothing to fix. --dry-run shows what it would start.",
      cmd: "fagi epoch run <run-id> --dry-run",
      hint: "Drop --dry-run to start it. It stops at its credit budget or time cap, whichever comes first.",
    },
    {
      title: "Follow it",
      body: "Its state, its step, the limits it holds to and, once it ends, its result.",
      cmd: "fagi epoch status <epoch-id>",
      hint: `fagi api epoch list --environment-id ${envId} lists this environment's Epochs.`,
    },
    {
      title: "Act on the one you choose",
      body: "Open a pull request with the winning candidate, or make it the environment's default agent version. Nothing ships on its own.",
      cmd: "fagi api epoch candidates pull-request open --id <epoch-id> --candidate-id <candidate-id>",
      hint: "To make it the default instead: fagi api epoch candidates make-default --id <epoch-id> --candidate-id <candidate-id>",
    },
  ];
}

export function agentPrompt({ envName, epochs }: RunFromCodeInput): string {
  const env = envName ? `the "${envName}" environment` : "this environment";
  const read = `Read run <run-id> of ${env} and summarise what failed and why`;
  return epochs ? `${read}, then start an Epoch on its failures.` : `${read}.`;
}

export const RUN_FROM_CODE_TABS: readonly RunFromCodeTab[] = Object.freeze([
  {
    id: "cli",
    label: "CLI",
    needs: CLIENT_NEEDS.cli,
    kind: "steps",
    steps: cliSteps,
  },
  {
    id: "python",
    label: "Python",
    needs: CLIENT_NEEDS.python,
    kind: "blocks",
    blocks: pythonBlocks,
  },
  {
    id: "node",
    label: "Node",
    needs: CLIENT_NEEDS.node,
    kind: "blocks",
    blocks: nodeBlocks,
  },
  {
    id: "mcp",
    label: "Your agent (MCP)",
    usesRunId: true,
    kind: "prompt",
    prompt: agentPrompt,
  },
  {
    id: "improve",
    label: "Improve",
    needs: CLIENT_NEEDS.cli,
    epoch: true,
    usesRunId: true,
    kind: "steps",
    intro: RUN_FROM_CODE_COPY.improveIntro,
    steps: improveSteps,
  },
  {
    id: "rl_train",
    label: "Train externally",
    kind: "rl_access",
  },
]);

export function openRewardExample({
  baseUrl,
  envName,
}: {
  baseUrl: string;
  envName: string;
}): string {
  const trimmedBase = baseUrl.replace(/\/+$/, "");
  return `import json
import os
import time
import requests

BASE = "${trimmedBase}"
ENV_NAME = "${envName}"
AUTH = {
    "X-Api-Key": os.environ["FI_RL_API_KEY"],
    "X-Secret-Key": os.environ["FI_RL_SECRET_KEY"],
}


def parse_sse(response: requests.Response) -> dict[str, str]:
    events: dict[str, str] = {}
    event_name = ""
    for line in response.text.splitlines():
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:") and event_name:
            events[event_name] = line[5:].strip()
    return events


# 1. Open a session (SSE returns task_id as the session ID)
open_resp = requests.post(
    f"{BASE}/create_session",
    headers={**AUTH, "X-Deployment": ENV_NAME, "Accept": "text/event-stream"},
    timeout=30,
)
open_resp.raise_for_status()
session_id = parse_sse(open_resp)["task_id"]
SESSION_HEADERS = {**AUTH, "X-Deployment": ENV_NAME, "X-Session-ID": session_id}

try:
    # 2. List train-split tasks (test split is refused)
    tasks_resp = requests.post(
        f"{BASE}/tasks",
        json={"split": "train"},
        headers=SESSION_HEADERS,
        timeout=30,
    )
    tasks_resp.raise_for_status()
    print("train tasks:", tasks_resp.json()["tasks"])

    # 3. Start an episode on train task 0 (retry while sandbox is starting)
    for _ in range(10):
        created = requests.post(
            f"{BASE}/create",
            json={"split": "train", "index": 0},
            headers=SESSION_HEADERS,
            timeout=60,
        )
        if created.status_code == 503 and created.headers.get("X-Backend-State") == "starting":
            time.sleep(2)
            continue
        created.raise_for_status()
        break

    # 4. Inspect tools and call a tool (SSE end event carries output.reward)
    tools = requests.get(f"{BASE}/task_tools", headers=SESSION_HEADERS, timeout=30).json()
    terminal_tool = tools["terminal_tool"]["name"]
    end_resp = requests.post(
        f"{BASE}/call",
        json={"name": terminal_tool, "input": {}},
        headers={**SESSION_HEADERS, "Accept": "text/event-stream"},
        timeout=60,
    )
    end_resp.raise_for_status()
    end_event = json.loads(parse_sse(end_resp)["end"])
    print("reward:", end_event["output"]["reward"])
finally:
    # 5. Release the episode and close the session
    requests.post(f"{BASE}/delete", headers=SESSION_HEADERS, timeout=30)
    requests.post(f"{BASE}/delete_session", headers=SESSION_HEADERS, timeout=30)`;
}

export function rlAccessLookupCommand({
  apiUrl,
  envId,
}: {
  apiUrl: string;
  envId: string;
}): string {
  const origin = apiUrl.replace(/\/+$/, "");
  return `curl -sS -H "X-Api-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" "${origin}/simulate/api/rl-access/${envId}/"`;
}

export const visibleTabs = (epochs: boolean): RunFromCodeTab[] =>
  RUN_FROM_CODE_TABS.filter((tab) => !tab.epoch || epochs);
