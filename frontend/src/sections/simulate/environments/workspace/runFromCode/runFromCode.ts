/*
  What Run from code shows, built from the clients that exist today: the
  `fagi` CLI (`fagi sim run` / `fagi epoch`), the Python and TypeScript SDKs
  (`client.simulation`), the REST API (the Scheduled CI recipe) and the MCP
  server's tools. Every command, method and endpoint here is real.
*/

import { formatRunCreditsUsd } from "src/api/simulate-environments/runCost";

export type RunFromCodeTabId =
  | "cli"
  | "python"
  | "node"
  | "ci"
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
        intro?: string;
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

// Concrete published client versions that carry `client.simulation.environments.run`,
// `client.simulation.epochs`, and the `fagi sim` / `fagi epoch` CLI commands.
// Both the Needs line and copyable install commands are built from these versions.
export const CLIENT_FIRST_WITH = Object.freeze({
  python: "0.9.0",
  node: "0.4.0",
  cli: "0.3.1",
});

export const CLIENT_NEEDS = Object.freeze({
  python: `futureagi ${CLIENT_FIRST_WITH.python} or later`,
  node: `@future-agi/sdk ${CLIENT_FIRST_WITH.node} or later`,
  cli: `@future-agi/cli ${CLIENT_FIRST_WITH.cli} or later`,
});

// Quoted so shells read >= as part of the version constraint rather than redirection.
export const CLIENT_INSTALL = Object.freeze({
  python: `pip install --upgrade "futureagi>=${CLIENT_FIRST_WITH.python}"`,
  node: `npm install "@future-agi/sdk@>=${CLIENT_FIRST_WITH.node}"`,
  cli: `npm install -g "@future-agi/cli@>=${CLIENT_FIRST_WITH.cli}"`,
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
  ciIntro:
    "A GitHub Actions workflow that runs this environment on a cron, pinned to one environment version, and fails the job when the pass rate falls below a threshold. It calls the REST API with curl and jq, which GitHub's runners have.",
  ciWorkflow: "Add .github/workflows/simulation.yml",
  ciSecrets:
    "Add FI_API_KEY and FI_SECRET_KEY from Keys as repository secrets. Set ENV_VERSION_ID to the version to pin: the Versions list of this environment names each version's ID.",
  ciSchedules: "Or let Future AGI run it on a schedule",
});

// Future AGI Cloud's API, used in the CI recipe when no install URL is given.
export const CLOUD_API_URL = "https://api.futureagi.com";
export const CI_PASS_THRESHOLD = 80;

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

// The workspace maximum (Settings → Usage Summary) caps a run started from
// any client: the server applies it when the request names no cap. The
// published CLI and SDKs have no per-run cap or cost estimate yet, so nothing
// here passes one. In dollars: a client that names no unit counts
// credits in $0.01, this app in $1.00.
const workspaceCapNote = (maxCredits?: number | null) =>
  maxCredits != null
    ? `The workspace maximum of ${formatRunCreditsUsd(maxCredits)} per run applies.`
    : "A workspace maximum, if one is set in Settings → Usage Summary, applies.";

export function cliSteps({
  envId,
  trials,
  maxCredits,
}: RunFromCodeInput): RunFromCodeStep[] {
  return [
    {
      title: "Install and sign in",
      body: "Once per machine. Sign in with an API key pair from Keys; in CI set FI_API_KEY and FI_SECRET_KEY instead.",
      cmd: CLI_INSTALL_AND_SIGN_IN,
    },
    {
      title: "Preview",
      body: "Prints what would run. Nothing runs, and it is not a cost estimate.",
      cmd: `fagi sim run --env ${envId} --suite <suite-version-id> --trials ${trials} --dry-run`,
      hint: `Find a suite version ID with: fagi sim suites list --env ${envId}`,
    },
    {
      title: "Run this environment",
      body: `Runs every scenario in that suite version against the default agent and environment versions and prints the run's ID. ${workspaceCapNote(maxCredits)}`,
      cmd: `fagi sim run --env ${envId} --suite <suite-version-id> --trials ${trials} --wait`,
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
  const run = `${pySetup(sdkUrls)}

env_id = "${envId}"

plan = client.simulation.environments.run_plan(env_id)
print(plan.runnable, plan.warnings)  # whether it can start; nothing runs

# ${workspaceCapNote(maxCredits)}
started = client.simulation.environments.run(env_id, trials=${trials})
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
  const run = `${jsSetup(sdkUrls)}

const envId = "${envId}";

// Whether it can start; nothing runs.
const plan = await client.simulation.environments.runPlan(envId);
console.log(plan.runnable, plan.warnings);

// ${workspaceCapNote(maxCredits)}
const started = await client.simulation.environments.run(envId, {
  trials: ${trials},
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

export function ciBlocks({
  envId,
  trials,
  sdkUrls,
  maxCredits,
}: RunFromCodeInput): RunFromCodeBlock[] {
  const apiUrl = sdkUrls?.apiUrl ?? CLOUD_API_URL;
  const maxCreditsField =
    maxCredits != null ? `, \\"max_credits\\": ${maxCredits}` : "";
  // The limit above is in $1.00 credits, as this app shows it.
  const creditUnitHeader =
    maxCredits != null
      ? `
            -H "X-FI-Credit-Unit: usd_1" \\`
      : "";
  const auth = '-H "X-Api-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY"';
  const workflow = `name: Scheduled simulation
on:
  schedule:
    - cron: "0 6 * * *" # every day at 06:00 UTC
  workflow_dispatch:

jobs:
  simulate:
    runs-on: ubuntu-latest
    timeout-minutes: 90
    env:
      FI_API_KEY: \${{ secrets.FI_API_KEY }}
      FI_SECRET_KEY: \${{ secrets.FI_SECRET_KEY }}
      FI_BASE_URL: ${apiUrl}
      ENV_ID: ${envId}
      ENV_VERSION_ID: <environment-version-id>
      PASS_THRESHOLD: ${CI_PASS_THRESHOLD}
    steps:
      - name: Start a run pinned to the environment version
        run: |
          curl -fsS -X POST "$FI_BASE_URL/simulate/api/harness-environments/$ENV_ID/run/" \\
            ${auth} \\
            -H "Idempotency-Key: gha-\${{ github.run_id }}-\${{ github.run_attempt }}" \\
            -H "Content-Type: application/json" \\${creditUnitHeader}
            -d "{\\"trials\\": ${trials}, \\"environment_version_id\\": \\"$ENV_VERSION_ID\\"${maxCreditsField}}" \\
            -o run.json
          echo "RUN_ID=$(jq -r .test_execution_id run.json)" >> "$GITHUB_ENV"
      - name: Wait for the run and check its pass rate
        run: |
          for attempt in $(seq 1 160); do
            curl -fsS ${auth} \\
              "$FI_BASE_URL/simulate/v3/test-executions/$RUN_ID/calls/?page_size=1" -o calls.json
            status=$(jq -r .execution.status calls.json)
            case "$status" in completed|failed|cancelled) break ;; esac
            sleep 30
          done
          rate=$(jq -r '.summary.pass_rate // 0' calls.json)
          echo "Run $RUN_ID: $status, pass rate $rate% (threshold $PASS_THRESHOLD%)"
          [ "$status" = "completed" ] || exit 1
          awk -v rate="$rate" -v min="$PASS_THRESHOLD" 'BEGIN { exit !(rate >= min) }'`;
  const schedules = `# Daily at 06:00 UTC, runs a named suite pinned to an environment version,
# keeps the history and emails you when the pass rate drops.
curl -fsS -X POST "${apiUrl}/simulate/api/harness-environments/${envId}/suite-schedules/" \\
  ${auth} \\
  -H "Content-Type: application/json" \\
  -d '{"named_suite_id": "<suite-id>", "environment_version_id": "<environment-version-id>", "cadence": "daily", "hour_utc": 6}'

# Each scheduled run's status, pass rate and regression flag
curl -fsS ${auth} \\
  "${apiUrl}/simulate/api/harness-environments/${envId}/suite-schedules/<schedule-id>/history/"`;
  return [
    { title: RUN_FROM_CODE_COPY.ciWorkflow, code: workflow },
    { title: RUN_FROM_CODE_COPY.ciSchedules, code: schedules },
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
    id: "ci",
    label: "Scheduled CI",
    kind: "blocks",
    intro: RUN_FROM_CODE_COPY.ciIntro,
    blocks: ciBlocks,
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
