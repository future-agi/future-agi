/* The agents page, one agent, its versions and its runs. */
import { uid } from "../../ids";
import { on, reply } from "../../router";
import { ENVIRONMENTS, newestFirst } from "../world/environments";
import { waitingAgents } from "../world/connectedAgents";
import { ENV_PROJECTS } from "../observe";
import { lastRunRow } from "./environments";
import { defaultsOf, has, paged } from "./shared";

// An agent connected here and not built on yet reads like one with no
// environment: same screens, nothing in them.
const agentOnly = (agent) => ({
  key: agent.id,
  agent,
  waiting: true,
  type: "chat",
  description: "",
  sourceKind: agent.sourceKind,
  repository: agent.repository,
  createdAt: agent.at,
  updatedAt: agent.at,
  runs: [],
  tools: [],
  environmentVersions: [{ n: 1 }],
  suiteVersions: [{ n: 1 }],
  agentVersions: [
    {
      id: agent.versionId,
      n: 1,
      label: "v1",
      at: agent.at,
      by: "Demo user",
      summary: "First version",
      digest: agent.id,
      ...agent.version,
    },
  ],
});
const everyAgent = () => [...waitingAgents().map(agentOnly), ...ENVIRONMENTS];
const envOfAgent = (id) => everyAgent().find((env) => env.agent.id === id);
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
  environment_count: env.waiting ? 0 : 1,
  tested_by_environment: !env.waiting,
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
  in_production: defaultsOf(env).agent === one.n,
  origin: one.fromEpoch ? "epoch" : null,
  preflight_status: "passed",
  environments_count: !env.waiting && defaultsOf(env).agent === one.n ? 1 : 0,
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
    everyAgent()
      .filter((env) => has(env.agent.name, query.search))
      .map((env) => ({
        ...base(env),
        latest_version: env.agentVersions.length,
        latest_version_id: env.agentVersions.at(-1).id,
        environments: env.waiting ? [] : [{ id: env.id, name: env.name }],
      })),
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

const PROMPT_FILE = "agent/prompt.md";
// Each version adds the line its summary describes to the prompt.
const promptLines = (env, n) => [
  env.prompt ?? "Answer the customer.",
  "",
  ...(env.rules ?? []).map((rule) => `- ${rule}`),
  ...env.agentVersions
    .filter((one) => one.n > 1 && one.n <= n)
    .map((one) => `- ${one.summary}`),
];
const codeOf = (env, n) => ({
  "agent/main.py": `from agent.tools import TOOLS\n\nPROMPT = open("${PROMPT_FILE}").read()\n\n\ndef reply(model, messages):\n    return model.answer(PROMPT, messages, tools=TOOLS)\n`,
  [PROMPT_FILE]: `${promptLines(env, n).join("\n")}\n`,
  "agent/tools.py": `${env.tools
    .map(
      (tool) =>
        `def ${tool.name}(${Object.keys(tool.args).join(", ")}):\n    """${tool.description}"""\n    ...\n`,
    )
    .join(
      "\n\n",
    )}\n\nTOOLS = [${env.tools.map((tool) => tool.name).join(", ")}]\n`,
});
const withVersion = (handler) =>
  withAgent((env, request) => {
    const one = env.agentVersions.find(
      (version) => version.id === request.params.version_id,
    );
    return one
      ? handler(env, one, request)
      : reply(404, { detail: "This version was not found." });
  });
const codeTree = withVersion((env, one) => ({
  subfolder: "",
  files: Object.entries(codeOf(env, one.n)).map(([path, content]) => ({
    path,
    size: content.length,
    kind: "text",
  })),
  truncated: false,
}));
const codeFile = withVersion((env, one, { query }) => {
  const content = codeOf(env, one.n)[query.path];
  return content
    ? {
        path: query.path,
        size: content.length,
        kind: "text",
        language: query.path.endsWith(".py") ? "python" : "markdown",
        content,
      }
    : reply(404, { detail: "This file was not found." });
});

/* What changed in the code between two versions: lines of the prompt. */
const changedLines = (env, one, against) => {
  const before = promptLines(env, against.n);
  const after = promptLines(env, one.n);
  const grew = after.length >= before.length;
  const [short, long] = grew ? [before, after] : [after, before];
  return { grew, kept: short, moved: long.slice(short.length) };
};
const againstOf = (env, one, query) =>
  env.agentVersions.find((v) => v.id === query.against) ??
  env.agentVersions.find((v) => v.n === one.n - 1);

const codeChanges = withVersion((env, one, { query }) => {
  const against = againstOf(env, one, query);
  return {
    against: against?.id ?? null,
    files: against ? [{ path: PROMPT_FILE, status: "modified" }] : [],
    unavailable: against ? "" : "first_version",
  };
});
const codeCompare = withVersion((env, one, { query }) => {
  const against = againstOf(env, one, query);
  const { grew, moved } = against
    ? changedLines(env, one, against)
    : { grew: true, moved: [] };
  const counts = {
    additions: grew ? moved.length : 0,
    deletions: grew ? 0 : moved.length,
  };
  return {
    version: one.id,
    against: against?.id ?? null,
    unavailable: against ? "" : "first_version",
    same_code: !moved.length,
    env_changed: false,
    files: moved.length
      ? [
          {
            path: PROMPT_FILE,
            previous_path: null,
            status: "modified",
            kind: "text",
            ...counts,
            collapsed: false,
          },
        ]
      : [],
    total_files: moved.length ? 1 : 0,
    ...counts,
    truncated: false,
  };
});
const codePatches = withVersion((env, one, { query }) => {
  const against = againstOf(env, one, query);
  if (!against) return { version: one.id, against: "", files: [] };
  const { grew, kept, moved } = changedLines(env, one, against);
  const context = kept.slice(-3);
  const start = kept.length - context.length + 1;
  return {
    version: one.id,
    against: against.id,
    files: [
      {
        path: PROMPT_FILE,
        kind: "text",
        unchanged: !moved.length,
        hunks: [
          {
            old_start: start,
            old_lines: context.length + (grew ? 0 : moved.length),
            new_start: start,
            new_lines: context.length + (grew ? moved.length : 0),
            lines: [
              ...context.map((line) => ` ${line}`),
              ...moved.map((line) => `${grew ? "+" : "-"}${line}`),
            ],
          },
        ],
      },
    ],
  };
});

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
const VERSION = `${BASE}/{agent_id}/versions/{version_id}`;
export const agentRoutes = [
  on(`get ${BASE}/`, list),
  on(`get ${BASE}/connected/`, connected),
  on(`get ${BASE}/{agent_id}/`, detail),
  on(
    `get ${BASE}/{agent_id}/versions/`,
    withAgent((env, { query }) =>
      paged(
        [...env.agentVersions].reverse().map((one) => versionRow(env, one)),
        query,
      ),
    ),
  ),
  on(`get ${BASE}/{agent_id}/versions/{version_id}/`, versionDetail),
  on(`get ${BASE}/{agent_id}/versions/{version_id}/agent/`, stored),
  on(`get ${BASE}/{agent_id}/versions/{version_id}/code/tree/`, codeTree),
  on(`get ${BASE}/{agent_id}/versions/{version_id}/code/file/`, codeFile),
  on(`get ${VERSION}/code/changes/`, codeChanges),
  on(`get ${VERSION}/code/compare/`, codeCompare),
  on(`get ${VERSION}/code/compare/patches/`, codePatches),
  on(`get ${VERSION}/values/`, () => ({
    names: [
      {
        name: "MODEL_API_KEY",
        required: true,
        made_by_environment: false,
        provider_key: true,
      },
    ],
    missing_required_names: [],
    required_choices: [],
    missing_required_choices: [],
    made_by_environment: [],
  })),
  on(`get ${BASE}/{agent_id}/runs/`, runs),
];
