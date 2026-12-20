// An in-memory stand-in for the hosted agent registry routes the Observe
// header uses, answering as EE c122eeagw (WRITE-PROTO-D6 on PROTO-1275-1276)
// under /omega/api/workspace/agents:
//   GET  /workspace/agents                          -> StudioAgentList
//   POST /workspace/agents  {name, type}            -> 201 StudioAgentListItem (project: "")
//   PUT  /workspace/agents/{id}/environments/{env}  exactly one of
//        {observeProjectId} | {deployment} | {clear: true} -> 200 StudioAgentListItem
// Writes require an Idempotency-Key header (same key + same request replays;
// same key + different request answers 409 idempotency_conflict). Refusals use
// EE's {schemaVersion, error: {code, message, detail: {refusal, ...}}} shape.
// Every request is logged in `requests` as {method, path, body?} and in
// `calls` with `{method, path, body, headers, idempotencyKey}`.

export const OMEGA_BASE = "/omega/api";
export const ENVIRONMENT_NAMES = ["local", "dev", "staging", "prod"];
export const AGENT_TYPES = ["workflow", "chat", "graph", "script", "other"];

function environment(name, fields = {}) {
  return {
    name,
    deployment: null,
    source: null,
    status: "none",
    observeProjectId: null,
    ...fields,
  };
}

/** The four environments in order, with `fields[name]` merged into each. */
export function environments(fields = {}) {
  return ENVIRONMENT_NAMES.map((name) => environment(name, fields[name]));
}

/** A StudioAgentListItem with every field the protocol names. */
export function agentItem({
  id,
  name,
  type = "workflow",
  owner = { kind: "user", display: "ana@example.com" },
  project = "default",
  envs = {},
  updatedAt = "2026-11-29T10:00:00.000Z",
  createdAt = "2026-11-20T10:00:00.000Z",
  activity = { lastRunAt: null, runs24h: 0, failed24h: 0, costUsd24h: null },
}) {
  return {
    id,
    name,
    owner,
    type,
    project,
    environments: environments(envs),
    createdAt,
    updatedAt,
    activity,
  };
}

export const SUPPORT_BOT = "agt_01JDSUPPORTB0T00000000000A";
export const BILLING_FLOW = "agt_01JDFL0WAGENT0000000000000";
export const TRIAGE = "agt_01JDTR1AGE000000000000000B";

/** Three agents: one with a deployment in prod, one holding another Observe project in dev. */
export function sampleAgents() {
  return [
    agentItem({
      id: SUPPORT_BOT,
      name: "Support bot",
      type: "chat",
      updatedAt: "2026-11-29T12:00:00.000Z",
      envs: {
        prod: {
          deployment: "dep-0123456789abcdef",
          source: "hosted",
          status: "live",
        },
      },
    }),
    agentItem({
      id: BILLING_FLOW,
      name: "Invoice flow",
      type: "workflow",
      updatedAt: "2026-11-29T11:00:00.000Z",
      envs: {
        dev: {
          observeProjectId: "project-other",
          source: "observe",
          status: "none",
        },
      },
    }),
    agentItem({
      id: TRIAGE,
      name: "Ticket triage",
      type: "graph",
      owner: null,
      updatedAt: "2026-11-29T09:00:00.000Z",
    }),
  ];
}

/** Build EE's refusal response tuple: [status, {schemaVersion, error: {code, message, detail: {refusal, ...}}}]. */
export function eeRefusal(
  status,
  code,
  cause,
  next,
  kind = "conflict",
  detail = {},
  retryable = false,
) {
  return [
    status,
    {
      schemaVersion: 1,
      error: {
        code,
        message: cause,
        detail: {
          ...detail,
          refusal: {
            kind,
            code,
            cause,
            next,
            retryable,
          },
        },
      },
    },
  ];
}

const refusal = (status, code, cause, next, kind, detail) =>
  eeRefusal(status, code, cause, next, kind, detail);

const invalid = (cause) =>
  refusal(
    400,
    "invalid_request",
    cause,
    "Check the request and send it again.",
    "invalid",
  );

const isPlainObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

function headerOf(init, name) {
  const headers = init?.headers;
  if (!headers) return null;
  if (typeof headers.get === "function") return headers.get(name);
  const needle = name.toLowerCase();
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === needle) return value;
  }
  return null;
}

function publicAgent(agent) {
  const copy = structuredClone(agent);
  copy.environments = (copy.environments || []).map(({ derived: _d, ...env }) => ({
    ...env,
    observeProjectId: env.observeProjectId ?? null,
  }));
  return copy;
}

/**
 * createAgentsMock({agents, now}) -> {fetch, requests, calls, agents(), setAgents()}
 * `fetch` is a fetch implementation for the shared Omega client.
 * `respond(method, path, body, meta)` may be set to answer a request before
 * the mock does (return undefined to fall through), for one-off refusals.
 */
export function createAgentsMock({
  agents = sampleAgents(),
  now = () => "2026-11-30T04:00:00.000Z",
  base = OMEGA_BASE,
  requireIdempotencyKey = false,
} = {}) {
  let rows = structuredClone(agents);
  let seq = 0;
  const requests = [];
  const calls = [];
  const seenKeys = new Map();
  const mock = {
    requests,
    calls,
    respond: null,
    agents: () => structuredClone(rows),
    setAgents(next) {
      rows = structuredClone(next);
    },
    fetch: async (url, init = {}) => {
      const method = String(init.method || "GET").toUpperCase();
      const path = String(url).startsWith(base)
        ? String(url).slice(base.length)
        : String(url);
      let body;
      if (typeof init.body === "string" && init.body) {
        try {
          body = JSON.parse(init.body);
        } catch {
          body = init.body;
        }
      }
      const idempotencyKey = headerOf(init, "Idempotency-Key");
      requests.push(
        body === undefined ? { method, path } : { method, path, body },
      );
      calls.push({
        method,
        path,
        ...(body === undefined ? {} : { body }),
        headers: init.headers || {},
        idempotencyKey,
      });
      const override = mock.respond?.(method, path, body, {
        headers: init.headers || {},
        idempotencyKey,
      });
      let reply = override;
      if (!reply) {
        if (method === "POST" || method === "PUT") {
          const hasKey =
            typeof idempotencyKey === "string" && Boolean(idempotencyKey.trim());
          if (!hasKey && requireIdempotencyKey) {
            reply = refusal(
              400,
              "idempotency_required",
              "An Idempotency-Key header is required.",
              "Send the request again with an Idempotency-Key.",
              "invalid",
            );
          } else if (hasKey) {
            const fingerprint = JSON.stringify([method, path, body]);
            const prior = seenKeys.get(idempotencyKey);
            if (prior) {
              reply =
                prior.fingerprint === fingerprint
                  ? structuredClone(prior.reply)
                  : refusal(
                      409,
                      "idempotency_conflict",
                      "This Idempotency-Key was already used for a different change.",
                      "Start a new request and try again.",
                      "conflict",
                    );
            } else {
              reply = answer(method, path, body);
              if (reply[0] < 500) {
                seenKeys.set(idempotencyKey, {
                  fingerprint,
                  reply: structuredClone(reply),
                });
              }
            }
          } else {
            reply = answer(method, path, body);
          }
        } else {
          reply = answer(method, path, body);
        }
      }
      const [status, payload] = reply;
      return new Response(
        payload === undefined ? null : JSON.stringify(payload),
        {
          status,
          headers: { "content-type": "application/json" },
        },
      );
    },
  };

  const sorted = () =>
    [...rows]
      .sort((a, b) => (a.updatedAt < b.updatedAt ? 1 : -1))
      .map(publicAgent);

  // The environment of ANOTHER agent that already holds this project or
  // deployment (the same agent may move it between its own environments).
  function holderOf(key, value, exceptId) {
    for (const agent of rows) {
      if (agent.id === exceptId) continue;
      for (const env of agent.environments) {
        if (env[key] !== value) continue;
        return { agent, env };
      }
    }
    return null;
  }

  function create(body) {
    if (!isPlainObject(body)) return invalid("The body is not an object.");
    const keys = Object.keys(body);
    if (keys.some((key) => key !== "name" && key !== "type"))
      return invalid("Only name and type can be sent.");
    const name = typeof body.name === "string" ? body.name.trim() : "";
    if (!name || name.length > 80)
      return invalid("A name is 1 to 80 characters.");
    if (!AGENT_TYPES.includes(body.type))
      return invalid("That agent type is not one of the five.");
    if (rows.some((agent) => agent.name.toLowerCase() === name.toLowerCase()))
      return refusal(
        409,
        "name_taken",
        `An agent named "${name}" is already in this workspace.`,
        "Choose another name, or add the project to that agent.",
        "conflict",
      );
    seq += 1;
    // "agt_" + a 26-character Crockford ULID.
    const id = `agt_01JDNEW${String(seq).padStart(19, "0")}`;
    const at = now();
    const item = agentItem({
      id,
      name,
      type: body.type,
      project: "",
      createdAt: at,
      updatedAt: at,
    });
    rows.push(item);
    return [201, publicAgent(item)];
  }

  function put(id, envName, body) {
    const agent = rows.find((row) => row.id === id);
    if (!agent)
      return refusal(
        404,
        "not_found",
        "That agent is not in this workspace.",
        "Reload the agents list and choose again.",
        "not_found",
      );
    if (!ENVIRONMENT_NAMES.includes(envName))
      return invalid("The environment is one of local, dev, staging, prod.");
    if (!isPlainObject(body)) return invalid("The body is not an object.");
    const keys = Object.keys(body);
    if (keys.length !== 1)
      return invalid(
        "Send exactly one of observeProjectId, deployment or clear.",
      );
    const [key] = keys;
    const env = agent.environments.find((row) => row.name === envName);
    if (env.derived && env.deployment) {
      return refusal(
        409,
        "environment_derived",
        "This environment comes from a project deployment's environment label.",
        "Open the deployment and change its environment label there.",
        "conflict",
        { deploymentId: env.deployment },
      );
    }
    if (key === "clear") {
      if (body.clear !== true) return invalid("clear is true.");
      Object.assign(env, {
        deployment: null,
        source: null,
        status: "none",
        observeProjectId: null,
      });
    } else if (key === "observeProjectId" || key === "deployment") {
      const value = body[key];
      if (typeof value !== "string" || !value)
        return invalid(`${key} is a non-empty string.`);
      const taken = holderOf(key, value, agent.id);
      if (taken)
        return refusal(
          409,
          "environment_taken",
          key === "observeProjectId"
            ? "This Observe project is already in another agent."
            : "This deployment is already in another agent.",
          `Remove it from ${taken.agent.name} (${taken.env.name}) first, then add it here.`,
          "conflict",
          { agentId: taken.agent.id },
        );
      if (key === "observeProjectId") {
        Object.assign(env, {
          observeProjectId: value,
          deployment: null,
          source: "observe",
          status: agent.activity.runs24h > 0 ? "live" : "none",
        });
      } else {
        Object.assign(env, {
          deployment: value,
          observeProjectId: null,
          source: "hosted",
          status: "live",
        });
      }
    } else {
      return invalid(
        "Send exactly one of observeProjectId, deployment or clear.",
      );
    }
    agent.updatedAt = now();
    return [200, publicAgent(agent)];
  }

  function answer(method, path, body) {
    const [route] = path.split("?");
    if (route === "/workspace/agents") {
      if (method === "GET") return [200, { agents: sorted() }];
      if (method === "POST") return create(body);
    }
    const match = route.match(
      /^\/workspace\/agents\/([^/]+)\/environments\/([^/]+)$/,
    );
    if (match && method === "PUT")
      return put(
        decodeURIComponent(match[1]),
        decodeURIComponent(match[2]),
        body,
      );
    return refusal(
      404,
      "not_found",
      "No such route.",
      "Check the address.",
      "not_found",
    );
  }

  return mock;
}
