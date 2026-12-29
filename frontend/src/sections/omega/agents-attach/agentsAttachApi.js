import {
  idempotencyHeader,
  newIdempotencyKey,
} from "src/sections/omega/deployments/api/idempotency";
import {
  createOmegaClient,
  requireList,
} from "src/sections/omega/shared/omegaClient";

import { ENVIRONMENT_NAMES } from "./attachModel";
import {
  plainObject,
  rawRefusalDeploymentId,
  rawRefusalOf,
  refusalAgentId,
  refusalApprovalId,
} from "./refusal";

export {
  refusalAgentId,
  refusalApprovalId,
  refusalDeploymentId,
  refusalOf,
} from "./refusal";

/**
 * Client for the hosted agent registry routes the Observe header writes
 * (WRITE-PROTO-D6 on PROTO-1275-1276, EE c122eeagw), through the shared Omega
 * client at /omega/api/workspace/agents:
 *   list()                              GET  /workspace/agents
 *   create({name, type}, opts)          POST /workspace/agents (201, project: "")
 *   attach(id, env, projectId, opts)    PUT  /workspace/agents/{id}/environments/{env}  {observeProjectId}
 *   attachDeployment(id, env, dep, opts) PUT /workspace/agents/{id}/environments/{env}  {deployment}
 *   clear(id, env, opts)                PUT  /workspace/agents/{id}/environments/{env}  {clear: true}
 * Every write carries an Idempotency-Key header. The actor comes from the
 * request's credential: no body ever carries an owner or actor, and a PUT
 * body has exactly one key.
 */
const ROOT = "/workspace/agents";

function writeHeaders(options, kind) {
  const key = options?.idempotencyKey;
  return idempotencyHeader(key === undefined ? newIdempotencyKey(kind) : key);
}

export const agentsAttachRoutes = {
  list: () => ROOT,
  create: () => ROOT,
  environment: (id, env) => {
    if (!ENVIRONMENT_NAMES.includes(env))
      throw new TypeError(
        `An environment is one of ${ENVIRONMENT_NAMES.join(", ")}, got ${JSON.stringify(env)}`,
      );
    if (typeof id !== "string" || !id)
      throw new TypeError("An agent id is a non-empty string.");
    return `${ROOT}/${encodeURIComponent(id)}/environments/${env}`;
  },
};

/**
 * The shared client keeps a refused answer's `error.detail` object on the
 * OmegaError it throws, but not Core's plural `error.details`, nor the
 * protocol's `error.refusal`. This fetch wrapper reads the refusal and its
 * ids from any of the three shapes (shared/refusal.js) and normalises them
 * to `error.detail.{refusal, agentId, approvalId, deploymentId}` (and the
 * refusal's code to `error.code` when the body names none), so refusalOf()
 * reads them off the OmegaError. Successful answers and bodies without a
 * refusal pass through untouched.
 */
export function withRefusalEnvelope(fetchImpl) {
  return async (url, init) => {
    const response = await fetchImpl(url, init);
    if (response.ok) return response;
    let body;
    try {
      body = JSON.parse(await response.clone().text());
    } catch {
      return response;
    }
    const error = plainObject(body?.error);
    const refusal = rawRefusalOf(error);
    if (!refusal) return response;
    const agentId = refusalAgentId(error);
    const approvalId = refusalApprovalId(error);
    const deploymentId = rawRefusalDeploymentId(error);
    const next = {
      ...body,
      error: {
        ...error,
        ...(typeof error.code === "string" || typeof refusal.code !== "string"
          ? {}
          : { code: refusal.code }),
        detail: {
          ...(plainObject(error.detail) || {}),
          refusal,
          ...(agentId ? { agentId } : {}),
          ...(approvalId ? { approvalId } : {}),
          ...(deploymentId ? { deploymentId } : {}),
        },
      },
    };
    return new Response(JSON.stringify(next), {
      status: response.status,
      statusText: response.statusText,
      headers: response.headers,
    });
  };
}

/** @param {{ omegaJson: Function }} deps */
export function createAgentsAttachApi({ omegaJson }) {
  return {
    /** -> StudioAgentListItem[] (newest updatedAt first; each env has observeProjectId: string|null) */
    list: async (init) =>
      requireList(await omegaJson(agentsAttachRoutes.list(), init), "agents"),
    /** -> 201 StudioAgentListItem (project: ""); 409 name_taken; 400 idempotency_required */
    create: async ({ name, type }, options = {}) =>
      omegaJson(agentsAttachRoutes.create(), {
        method: "POST",
        json: { name: String(name ?? "").trim(), type },
        headers: writeHeaders(options, "agent-create"),
      }),
    /** -> StudioAgentListItem; 409 environment_taken | environment_derived; 404 not_found */
    attach: async (id, env, observeProjectId, options = {}) => {
      if (typeof observeProjectId !== "string" || !observeProjectId)
        throw new TypeError("An Observe project id is a non-empty string.");
      return omegaJson(agentsAttachRoutes.environment(id, env), {
        method: "PUT",
        json: { observeProjectId },
        headers: writeHeaders(options, "agent-env"),
      });
    },
    /** -> StudioAgentListItem; binds an environment to a deployment id */
    attachDeployment: async (id, env, deployment, options = {}) => {
      if (typeof deployment !== "string" || !deployment)
        throw new TypeError("A deployment id is a non-empty string.");
      return omegaJson(agentsAttachRoutes.environment(id, env), {
        method: "PUT",
        json: { deployment },
        headers: writeHeaders(options, "agent-env"),
      });
    },
    /** -> StudioAgentListItem with that environment empty */
    clear: async (id, env, options = {}) =>
      omegaJson(agentsAttachRoutes.environment(id, env), {
        method: "PUT",
        json: { clear: true },
        headers: writeHeaders(options, "agent-env"),
      }),
  };
}

/**
 * The client over a refusal-aware shared Omega client. Tests and the mock
 * harness pass their own fetchImpl and mintAssertion.
 */
export function createAgentsAttachClient({
  fetchImpl = (...args) => globalThis.fetch(...args),
  mintAssertion,
  basePath,
} = {}) {
  const { omegaJson } = createOmegaClient({
    ...(basePath ? { basePath } : {}),
    fetchImpl: withRefusalEnvelope(fetchImpl),
    ...(mintAssertion ? { mintAssertion } : {}),
  });
  return createAgentsAttachApi({ omegaJson });
}

let defaultApi = null;

/** The app's client, made on first use. */
export function defaultAgentsAttachApi() {
  if (!defaultApi) defaultApi = createAgentsAttachClient();
  return defaultApi;
}
