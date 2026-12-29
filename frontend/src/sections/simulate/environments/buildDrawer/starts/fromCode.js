/*
  Verified "Build from code" commands and snippets:
  - CLI: @future-agi/cli 0.3.1+ (`fagi sim env create`, `fagi sim suites list`, `fagi sim run`)
  - Python SDK: futureagi 0.9.0+ (`fi.Client`, `client.simulation.jobs`, `client.simulation.environments`)
  - Coding agent: Future AGI MCP server (`claude mcp add futureagi --transport http ...`)
*/

export const BUILD_FROM_CODE_NEEDS = Object.freeze({
  cli: "Needs @future-agi/cli 0.3.1+.",
  python: "Needs futureagi 0.9.0+ (pip install --upgrade futureagi).",
});

export const CLI_STEPS = Object.freeze([
  {
    title: "Install and sign in",
    body: "Once per machine. Sign in with an API key pair from Build → Keys; in CI set FI_API_KEY and FI_SECRET_KEY.",
    cmd: "npm install -g @future-agi/cli && fagi auth login",
    hint: "Requires Node.js 22.15+ or 23.11+. Use fagi (fi is a shell keyword).",
  },
  {
    title: "Build an environment in Future AGI",
    body: "Uploads your agent folder and builds the world and scenarios in the cloud. Nothing runs on your machine.",
    cmd: "fagi sim env create --repo . --name my-environment --count 10 --yes --wait",
    hint: "Use --dry-run to check readiness and missing secrets before building.",
  },
  {
    title: "Run it and gate CI",
    body: "List the saved suite version, then run in Future AGI. --fail-under makes it a CI gate (exits 5 below threshold).",
    cmd: `fagi sim suites list --env <env-id>
fagi sim run --env <env-id> --suite <suite-version-id> --trials 3 --yes --wait --fail-under 0.9`,
    hint: "Closing your terminal never cancels the run. Follow anytime with fagi sim runs status <run-id> --wait.",
  },
]);

export const PYTHON_BUILD_AND_RUN = `# pip install --upgrade "futureagi>=0.9.0"
# export FI_API_KEY="your-api-key" FI_SECRET_KEY="your-secret-key"
import uuid
from pathlib import Path
from fi import Client
from fi.platform import RequestOptions

client = Client()

# 1. Upload your agent folder and start the cloud build
skip = {".git", ".venv", "venv", "node_modules", "__pycache__"}
keep = lambda p: p.suffix == ".py" or p.name == "pyproject.toml" or (p.name.startswith("requirements") and p.suffix == ".txt")
files = [p for p in Path(".").rglob("*") if p.is_file() and not skip & set(p.parts) and keep(p)]
upload = client.simulation.jobs.upload_sources(
    files=files,
    paths=[p.as_posix() for p in files],
    name="my-environment",
)
job = client.simulation.jobs.create(
    agent={"connector": "auto"},
    source={"kind": "archive", "archive_artifact_id": str(upload.source_id)},
    artifacts={"level": "traces"},
    scenario_count=10,
    metadata={"name": "my-environment"},
    options=RequestOptions(idempotency_key=str(uuid.uuid4())),
)
env_id = job["job"]["job_id"]
built = client.simulation.wait_for_job(env_id)
if built["status"]["state"] != "completed":
    raise SystemExit(
        f"Build {env_id} stopped ({built['status']['state']}); answer or retry it in Future AGI, then run"
    )

# 2. Run your environment in Future AGI
started = client.simulation.environments.run(env_id, trials=3)
run = client.simulation.wait_for_run(
    str(started.job_id), test_execution_id=str(started.test_execution_id)
)
print(run["execution_status"])`;

export const PYTHON_BUILD_HELPER =
  "Uploads your local agent files and builds and runs in Future AGI (charged to your workspace). Create an API key pair under Build → Keys (Owner or Admin). Set FI_BASE_URL for self-hosted installs; voice agents like LiveKit require credentials in secret_refs.";

export const CLI_ENV_LOCATION =
  "Once the build finishes, the environment shows up in My environments.";

export const MCP_ADD_CMD =
  "claude mcp add futureagi --transport http https://api.futureagi.com/mcp";

export const AGENT_PROMPT =
  "Using your personal Future AGI key, build an environment for this agent with fagi sim env create --repo . --name my-environment --count 10 --yes --wait, then run it with fagi sim run --env <env-id> --suite <suite-version-id> --trials 3 --yes --wait and report every failing scenario and why.";

export const RL_ENVIRONMENT_COST_NOTE =
  "RL environments bill active sandbox minutes plus model credits and Evals, separate from direct AI Gateway usage.";
