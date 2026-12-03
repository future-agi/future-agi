/*
  Verified "Build from code" commands and prompts:
  - CLI: @future-agi/cli 0.3.1+ (`fagi sim env create`, `fagi sim suites list`, `fagi sim run`)
  - Coding agent: Future AGI MCP server (`claude mcp add futureagi --transport http ...`)
  Programmatic Python SDK build/run methods are not yet released in `futureagi==0.8.1`.
*/

export const BUILD_FROM_CODE_NEEDS = Object.freeze({
  cli: "Needs @future-agi/cli 0.3.1+.",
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

export const MCP_ADD_CMD =
  "claude mcp add futureagi --transport http https://api.futureagi.com/mcp";

export const AGENT_PROMPT =
  "Using your personal Future AGI key, build an environment for this agent with fagi sim env create --repo . --name my-environment --count 10 --yes --wait, then run it with fagi sim run --env <env-id> --suite <suite-version-id> --trials 3 --yes --wait and report every failing scenario and why.";
