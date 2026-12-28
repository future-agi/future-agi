/* Connecting a code agent: GitHub, the scan that finds the agents in it, and
   the checks before a build. */
import { DAY, SECOND, ago, digest, newId } from "../../ids";
import { on, reply } from "../../router";
import {
  GITHUB_CONNECTION,
  REPOSITORIES,
  connectAgent,
  connectedAgent,
} from "../world/connectedAgents";
import { ENVIRONMENTS } from "../world/environments";
import { paged } from "./shared";

const SCAN_MS = 4 * SECOND;
const scans = new Map();

const connections = ({ query }) => {
  const github = {
    id: GITHUB_CONNECTION,
    platform: "github",
    display_name: "maple-lane",
    host_url: "https://github.com",
    status: "active",
    status_message: null,
    external_project_name: "maple-lane",
    last_synced_at: ago(DAY),
    created_at: ago(41 * DAY),
  };
  const found = !query.platform || query.platform === "github" ? [github] : [];
  return {
    status: true,
    result: {
      metadata: {
        total_count: found.length,
        current_page: 0,
        page_size: 20,
        total_pages: 1,
        next_page: null,
      },
      connections: found,
    },
  };
};

const repositories = ({ query }) => ({
  status: true,
  result: {
    repositories: REPOSITORIES.filter((one) =>
      one.full_name.includes((query.q ?? "").toLowerCase()),
    ).map(({ agents, ...one }) => one),
    next_page: null,
  },
});

const branches = () => ({
  status: true,
  result: {
    branches: [
      { name: "main", is_default: true },
      { name: "staging", is_default: false },
    ],
  },
});

const nameOf = (repository) =>
  String(repository ?? "")
    .replace(/^https?:\/\/github\.com\//, "")
    .replace(/\.git$|\/$/g, "");

const startScan = ({ body }) => {
  const id = newId("scan");
  scans.set(id, { ...body, startedAt: Date.now() });
  return reply(202, { id, status: "pending" });
};

const foundAgent = (repository) => (one) => ({
  ...one,
  entry_options: [{ path: one.entry, reason: "start_command" }],
  framework: null,
  confidence: "high",
  evidence: [`${one.entry} starts the agent`],
  env_names: ["MODEL_API_KEY"],
  required_env_names: [],
  required_env_choices: [],
  estimates: { tools: 3, prompt_files: 1, tools_counted: true },
  instrumentation: "none",
  code_project: null,
  connected_agent_id:
    (!one.subfolder &&
      ENVIRONMENTS.find((env) => env.repository === repository)?.agent.id) ||
    null,
});

const scan = ({ params }) => {
  const one = scans.get(params.scan_id);
  if (!one) return reply(404, { detail: "This scan was not found." });
  const repository = one.repository ? nameOf(one.repository) : null;
  const base = {
    id: params.scan_id,
    kind: one.kind ?? "github",
    repository,
    ref: one.ref ?? "main",
    commit_sha: digest(repository ?? "upload").slice(0, 40),
    agents: [],
    truncated: false,
    error: null,
    failure: null,
  };
  if (one.stopped) return { ...base, status: "none" };
  if (Date.now() - one.startedAt < SCAN_MS)
    return { ...base, status: "running" };
  const known = REPOSITORIES.find((repo) => repo.full_name === repository);
  // An upload or an unlisted link has the one agent at its root.
  const agents = (known?.agents ?? REPOSITORIES[0].agents.slice(0, 1)).map(
    foundAgent(repository),
  );
  return { ...base, status: agents.length ? "found" : "none", agents };
};

const stopScan = ({ params }) => {
  const one = scans.get(params.scan_id);
  if (one) one.stopped = true;
  return { id: params.scan_id, status: "none" };
};

const connect = ({ body }) => {
  const source = body.source ?? body;
  const repository = source.repository ? nameOf(source.repository) : null;
  const agent = connectAgent({
    name: body.name || body.agent_name || "Returns desk",
    provider: repository ? "github" : "upload",
    repository,
    sourceKind: repository ? "github" : "archive",
    version: { ref: source.ref ?? "main", commit: digest(newId()).slice(0, 7) },
  });
  return reply(201, {
    agent_id: agent.id,
    version_id: agent.versionId,
    exists: false,
  });
};

const preflight = () => ({
  ready_to_submit: true,
  state: "connected",
  verdict: "pass",
  warnings: [],
  blocks: [],
  info_notes: [],
  checks: [
    ["source", "Code can be read", "We can read the code at this commit."],
    ["agent", "Agent found", "The entry file starts the agent."],
    ["credentials", "Keys", "No required key is missing."],
  ].map(([id, label, detail]) => ({
    id,
    label,
    status: "passed",
    detail,
    missing: [],
    fix: null,
  })),
  credentials: {
    scanned_files: 14,
    detected_connectors: [],
    requirements: [],
    credential_choices: [],
    probe: [],
    verdict: "pass",
  },
  parallelism_enabled: true,
  effective_parallelism: 4,
  resource_profile: null,
  snapshot: {},
  rejected: [],
  credential_files: [],
});

const REPOS = "/integrations/connections/{connection_id}/repositories";
export const connectRoutes = [
  on("get /integrations/connections/", connections),
  on(`get ${REPOS}/`, repositories),
  on(`get ${REPOS}/{repository_id}/branches/`, branches),
  on("get /simulate/agents/connect/availability/", () => ({
    reading_enabled: true,
    github_app_configured: true,
    hosted_runner_ready: true,
    hosted_runner_blockers: [],
  })),
  on("post /simulate/agents/scan/", startScan),
  on("get /simulate/agents/scan/{scan_id}/", scan),
  on("get /simulate/agents/scan/{scan_id}/logs/", (request) =>
    paged([], request.query),
  ),
  on("post /simulate/agents/scan/{scan_id}/stop/", stopScan),
  on("post /simulate/agents/connect/", connect),
  on("post /simulate/api/harness-jobs/preflight/", preflight),
  on("post /simulate/api/harness-jobs/sources/", () =>
    reply(201, {
      source_id: newId("upload"),
      name: "returns-desk",
      file_count: 1,
      total_bytes: 4096,
    }),
  ),
  on(
    "get /simulate/agent-definitions/{agent_id}/build-preflight/",
    ({ params }) =>
      connectedAgent(params.agent_id)
        ? preflight()
        : reply(404, { detail: "This agent was not found." }),
  ),
];
