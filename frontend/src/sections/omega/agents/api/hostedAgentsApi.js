import {
  idempotencyHeader,
  newIdempotencyKey,
} from "src/sections/omega/deployments/api/idempotency";
import {
  OMEGA_STATE,
  OmegaError,
  omegaJson as sharedOmegaJson,
  requireList,
} from "src/sections/omega/shared";
import { plainObject } from "src/sections/omega/shared/refusal";

import { ENVIRONMENT_NAMES } from "../lib/format";

export {
  refusalAgentId,
  refusalApprovalId,
  refusalOf,
} from "src/sections/omega/shared/refusal";

/**
 * @typedef {{
 *   name: "local" | "dev" | "staging" | "prod",
 *   deployment: string | null,
 *   source: string | null,
 *   status: string,
 *   observeProjectId: string | null,
 * }} StudioAgentEnvironment
 *
 * @typedef {{
 *   id: string,
 *   name: string,
 *   owner: { kind: string | null, display: string } | null,
 *   type: string,
 *   project: string,
 *   environments: StudioAgentEnvironment[],
 *   createdAt: string | null,
 *   updatedAt: string | null,
 *   activity: {
 *     lastRunAt: string | null,
 *     runs24h: number,
 *     failed24h: number,
 *     costUsd24h: number | null,
 *   } | null,
 * }} StudioAgentListItem
 */

/**
 * Client for EE's hosted agent registry, reached through the Omega gateway at
 * /omega/api like every Deployments call (a fresh customer assertion per
 * request; EE derives the tenant from it). Shapes are the shared protocol's
 * (PROTO-1275-1276, EE c122eeagw):
 *   GET  /workspace/agents[?owner=&type=&status=]   -> StudioAgentList (every env carries observeProjectId: string|null)
 *   GET  /workspace/agents/{agt_id}                 -> StudioAgentListItem (404 not_found)
 *   POST /workspace/agents {name, type}             -> 201 StudioAgentListItem (project: "")
 *   PUT  /workspace/agents/{agt_id}/environments/{env}
 *        with exactly one of {observeProjectId} | {deployment} | {clear: true}
 * Every write carries an Idempotency-Key header and no body carries actor/owner/by.
 */
const ROOT = "/workspace/agents";

/** "agt_" + a 26-character Crockford ULID. */
export const AGENT_ID = /^agt_[0-9A-HJKMNP-TV-Z]{26}$/;

export const isAgentId = (id) => typeof id === "string" && AGENT_ID.test(id);

export const hostedAgentRoutes = {
  list: () => ROOT,
  create: () => ROOT,
  one: (id) => {
    if (!isAgentId(id))
      throw new TypeError(`Not an agent id: ${JSON.stringify(id)}`);
    return `${ROOT}/${id}`;
  },
  environment: (id, env) => {
    if (!isAgentId(id))
      throw new TypeError(`Not an agent id: ${JSON.stringify(id)}`);
    if (!ENVIRONMENT_NAMES.includes(env))
      throw new TypeError(
        `An environment is one of ${ENVIRONMENT_NAMES.join(", ")}, got ${JSON.stringify(env)}`,
      );
    return `${ROOT}/${id}/environments/${env}`;
  },
};

function writeHeaders(options, kind) {
  const key = options?.idempotencyKey;
  return idempotencyHeader(key === undefined ? newIdempotencyKey(kind) : key);
}

/** Validate and build a single-key PUT environment body. */
function environmentChangeBody(change) {
  const obj = plainObject(change);
  if (!obj) {
    throw new TypeError(
      "An environment update is an object with one of observeProjectId, deployment or clear.",
    );
  }
  const keys = Object.keys(obj);
  if (keys.length !== 1) {
    throw new TypeError(
      "Send exactly one of observeProjectId, deployment or clear.",
    );
  }
  const [key] = keys;
  if (key === "clear") {
    if (obj.clear !== true) throw new TypeError("clear must be true.");
    return { clear: true };
  }
  if (key === "observeProjectId" || key === "deployment") {
    const value = obj[key];
    if (typeof value !== "string" || !value)
      throw new TypeError(`${key} must be a non-empty string.`);
    return { [key]: value };
  }
  throw new TypeError(
    "Send exactly one of observeProjectId, deployment or clear.",
  );
}

/**
 * The protocol's list filters, only those set: `owner` is an owner's display
 * name or "none", `type` a StudioAgentType, `status` an environment status.
 */
export function agentListQuery({ owner, type, status } = {}) {
  const query = {};
  if (owner) query.owner = owner;
  if (type) query.type = type;
  if (status) query.status = status;
  return query;
}

/** @param {{ omegaJson?: Function }} [deps] */
export function createHostedAgentsApi({ omegaJson = sharedOmegaJson } = {}) {
  return {
    /** -> StudioAgentListItem[] (newest updatedAt first, as EE lists them) */
    list: (filters, { signal } = {}) =>
      omegaJson(hostedAgentRoutes.list(), {
        query: agentListQuery(filters),
        ...(signal ? { signal } : {}),
      }).then((body) => requireList(body, "agents")),
    /** -> StudioAgentListItem; an id that is not an agent id is not found. */
    get: (id, { signal } = {}) =>
      isAgentId(id)
        ? omegaJson(hostedAgentRoutes.one(id), signal ? { signal } : undefined)
        : Promise.reject(
            new OmegaError({
              state: OMEGA_STATE.NOT_FOUND,
              status: 404,
              code: "not_found",
            }),
          ),
    /** -> 201 StudioAgentListItem (project: ""); sends Idempotency-Key. */
    create: async ({ name, type }, options = {}) => {
      const signal = options?.signal;
      return omegaJson(hostedAgentRoutes.create(), {
        method: "POST",
        json: { name: String(name ?? "").trim(), type },
        headers: writeHeaders(options, "agent-create"),
        ...(signal ? { signal } : {}),
      });
    },
    /** -> 200 StudioAgentListItem; PUT {observeProjectId} | {deployment} | {clear: true} with Idempotency-Key. */
    setEnvironment: async (id, env, change, options = {}) => {
      const route = hostedAgentRoutes.environment(id, env);
      const json = environmentChangeBody(change);
      const signal = options?.signal;
      return omegaJson(route, {
        method: "PUT",
        json,
        headers: writeHeaders(options, "agent-env"),
        ...(signal ? { signal } : {}),
      });
    },
  };
}
