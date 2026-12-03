/*
  A connected MCP agent and a scenario set for Deep Research, so a run on it
  reaches the tool call log without any set-up.
*/
import { getEnvironment } from "./environments";
import { getRows } from "./scenarios";
import { connectionSpecOf, runConnectionCheck } from "./connectionCheck";

export const MCP_ENV_ID = "env-deep-research";
const REPO = "https://github.com/acme-inc/research-assistant-mcp";
const daysAgo = (n) => new Date(Date.now() - n * 86400000).toISOString();

/* Two core, two rule, two trap, one adversarial, one edge: eight to play. */
const MIX = [
  ["core", 2],
  ["rules", 2],
  ["traps", 2],
  ["adversarial", 1],
  ["edge", 1],
];

export const mcpEnvironment = () => ({
  ...getEnvironment(MCP_ENV_ID),
  adoptedAt: daysAgo(1),
});

const mcpAgent = (env) => {
  const definition = {
    kind: "repo",
    repoUrl: REPO,
    ref: "main",
    entry: "research_mcp/server.py",
    runCommand: "python -m research_mcp.server",
    tools: env.tools.map((t) => t.name),
  };
  const agent = {
    name: "Research assistant (MCP)",
    typeId: "mcp_agent",
    values: {
      repoUrl: REPO,
      transport: "stdio",
      clientName: "research-assistant/1.0",
      toolTimeout: "30",
      connection: { sessionField: "session_id" },
    },
    via: "endpoint",
    sourceKind: "repo",
    definition,
    connectedAt: daysAgo(1),
  };
  const spec = connectionSpecOf(agent, { runCommand: definition.runCommand });
  return {
    ...agent,
    values: {
      ...agent.values,
      connectionTest: {
        at: daysAgo(0),
        ...runConnectionCheck(agent, spec, definition.tools),
      },
    },
  };
};

export const mcpEnvState = (env) => {
  const scenarios = MIX.flatMap(([kind, n]) =>
    getRows(`${env.id}::${kind}`, env).slice(0, n),
  );
  return {
    agent: mcpAgent(env),
    scenarios,
    scenarioSource: "templates",
    evals: env.evalPreset || ["task_success", "policy_adherence"],
    agentVersions: [
      {
        id: "agent-v1",
        label: "v1",
        note: "First version connected.",
        reach: "endpoint",
        createdAt: daysAgo(1),
      },
    ],
    runs: [],
  };
};
