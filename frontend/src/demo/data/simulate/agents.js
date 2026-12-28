/* The agents page, one agent, its versions and its runs. */
import { uid } from "../../ids";
import { on, reply } from "../../router";
import { ENVIRONMENTS, newestFirst } from "../world/environments";
import { ENV_PROJECTS } from "../observe";
import { lastRunRow } from "./environments";
import { defaultsOf, has, paged } from "./shared";

const envOfAgent = (id) => ENVIRONMENTS.find((env) => env.agent.id === id);
const withAgent = (handler) => (request) => {
  const env = envOfAgent(request.params.agent_id);
  return env
    ? handler(env, request)
    : reply(404, { detail: "This agent was not found." });
};
const isCode = (env) => env.sourceKind === "github";
const project = (env) => ENV_PROJECTS[env.key] ?? null;

const base = (env) => ({
  id: env.agent.id,
  agent_name: env.agent.name,
  agent_type: env.type === "voice" ? "voice" : "text",
  contact_number: env.type === "voice" ? "+1 555 010 0142" : null,
  inbound: true,
  target_speaks_first: false,
  description: env.description,
  assistant_id: null,
  provider: env.type === "voice" ? "vapi" : null,
  language: "en",
  languages: ["en"],
  organization: uid("org"),
  workspace: uid("workspace"),
  knowledge_base: null,
  created_at: env.createdAt,
  updated_at: env.updatedAt,
  agent_kind: env.type === "voice" ? null : "source",
  source: env.type === "voice" ? "vapi" : isCode(env) ? "github" : "archive",
  version_count: env.agentVersions.length,
  environment_count: 1,
  tested_by_environment: true,
  observe_project: project(env),
});

const versionRow = (env, one) => ({
  id: one.id,
  version_number: one.n,
  version_name: null,
  version_name_display: one.label,
  status: defaultsOf(env).agent === one.n ? "active" : "archived",
  status_display: defaultsOf(env).agent === one.n ? "Active" : "Archived",
  score: null,
  test_count: env.runs.filter((run) => run.agent === one.n).length,
  pass_rate: null,
  description: one.summary,
  commit_message: one.summary,
  is_active: defaultsOf(env).agent === one.n,
  is_latest: one === env.agentVersions.at(-1),
  in_production: one.n === Math.max(1, env.agentVersions.length - 1),
  origin: one.fromEpoch ? "epoch" : null,
  preflight_status: "passed",
  environments_count: 1,
  library_skills: [],
  ...(isCode(env) && {
    source: {
      kind: "github",
      repository: env.repository,
      ref: one.ref,
      commit_sha: one.commit,
    },
  }),
  created_at: one.at,
});

const list = ({ query }) =>
  paged(
    ENVIRONMENTS.filter((env) => has(env.agent.name, query.search)).map(
      (env) => ({
        ...base(env),
        latest_version: env.agentVersions.length,
        latest_version_id: env.agentVersions.at(-1).id,
        environments: [{ id: env.id, name: env.name }],
      }),
    ),
    query,
  );

const detail = withAgent((env) => {
  const rows = [...env.agentVersions]
    .reverse()
    .map((one) => versionRow(env, one));
  return {
    ...base(env),
    api_key: "",
    versions: rows,
    active_version: rows.find((one) => one.is_active) ?? rows[0],
    observability_enabled: Boolean(project(env)),
    observability_provider: null,
    observe_project: project(env) && { ...project(env), has_traces: true },
    connected: true,
  };
});

const versionDetail = withAgent((env, { params }) => {
  const one = env.agentVersions.find((v) => v.id === params.version_id);
  if (!one) return reply(404, { detail: "This version was not found." });
  return {
    ...versionRow(env, one),
    agent_definition: env.agent.id,
    organization: uid("org"),
    configuration_snapshot: { description: env.prompt ?? env.description },
    agent_kind: base(env).agent_kind,
    updated_at: one.at,
  };
});

const stored = withAgent((env, { params }) => {
  const one = env.agentVersions.find((v) => v.id === params.version_id);
  if (!one || !env.tools.length)
    return reply(404, { detail: "Nothing was read for this version." });
  return {
    agent: {
      schema_version: "1.0",
      type: env.type,
      kind: "source",
      name: env.agent.name,
      provider_ref: null,
      behaviour: [
        {
          id: "main",
          shape: "single",
          instructions: env.prompt ?? env.description,
          tools: env.tools.map((tool) => tool.name),
          transitions: [],
        },
      ],
      tools: env.tools.map((tool) => ({
        name: tool.name,
        description: tool.description,
        kind: "function",
        parameters: null,
        endpoint: null,
      })),
      model: null,
      voice: null,
      telephony: [],
      supports: [],
      direction_answer: null,
      gaps: [],
      instrumentation: "none",
      setup_hash: one.digest,
      extension: {
        framework: null,
        source: { subfolder: "" },
        model_source: null,
        tool_binding: null,
      },
    },
    sdk_version: "1.0.0",
    stored_at: one.at,
    setup_stale: false,
    origin: "build",
  };
});

const runs = withAgent((env) => ({
  results: newestFirst(env.runs)
    .slice(0, 10)
    .map((run) => lastRunRow(env, run)),
}));

const connected = ({ query }) => {
  const env = ENVIRONMENTS.find(
    (one) => query.repository && one.repository === query.repository,
  );
  return {
    agent_id: env?.agent.id ?? null,
    agent_name: env?.agent.name ?? null,
    secret_refs: {},
  };
};

const BASE = "/simulate/agent-definitions";
export const agentRoutes = [
  on(`get ${BASE}/`, list),
  on(`get ${BASE}/connected/`, connected),
  on(`get ${BASE}/{agent_id}/`, detail),
  on(
    `get ${BASE}/{agent_id}/versions/`,
    withAgent((env) =>
      [...env.agentVersions].reverse().map((one) => versionRow(env, one)),
    ),
  ),
  on(`get ${BASE}/{agent_id}/versions/{version_id}/`, versionDetail),
  on(`get ${BASE}/{agent_id}/versions/{version_id}/agent/`, stored),
  on(`get ${BASE}/{agent_id}/runs/`, runs),
];
