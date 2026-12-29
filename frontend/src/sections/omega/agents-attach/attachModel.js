// What the Observe header reads from the hosted agents list (PROTO-1275-1276,
// WRITE-PROTO-D6): which agent and environment hold a project, what an
// environment holds, and where an agent's registry record lives.
import { hostedDeploymentPath } from "src/sections/omega/agents/lib/links";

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

export const ENVIRONMENT_NAMES = Object.freeze([
  "local",
  "dev",
  "staging",
  "prod",
]);

export const ENVIRONMENTS = Object.freeze([
  { name: "local", label: "Local" },
  { name: "dev", label: "Dev" },
  { name: "staging", label: "Staging" },
  { name: "prod", label: "Prod" },
]);

export const DEFAULT_ENVIRONMENT = "dev";

export const AGENT_TYPES = Object.freeze([
  { value: "workflow", label: "Workflow" },
  { value: "chat", label: "Chat" },
  { value: "graph", label: "Graph" },
  { value: "script", label: "Script" },
  { value: "other", label: "Other" },
]);

export const NAME_MAX = 80;

/** The hosted agent registry pages (run odepagents owns them). */
export const AGENT_RECORD_ROOT = "/dashboard/deployments/agents/hosted";

export function agentRecordPath(id) {
  return `${AGENT_RECORD_ROOT}/${encodeURIComponent(id)}`;
}

/** Hosted project deployment detail pages (only for real ^dep-[0-9a-f]{16}$ ids). */
export const DEPLOYMENT_RECORD_ROOT = "/dashboard/deployments";

export function deploymentRecordPath(id) {
  return hostedDeploymentPath(id);
}

/**
 * The first agent environment, in list order, whose observeProjectId is this
 * project: { agent, environment }, or null.
 */
export function findAttachment(agents, projectId) {
  if (!Array.isArray(agents) || !projectId) return null;
  for (const agent of agents) {
    for (const environment of agent?.environments || []) {
      if (environment?.observeProjectId === String(projectId))
        return { agent, environment };
    }
  }
  return null;
}

/** What an environment holds: {kind: "deployment"|"observe", value}, or null. */
export function occupantOf(environment) {
  if (!environment) return null;
  if (environment.observeProjectId)
    return { kind: "observe", value: environment.observeProjectId };
  if (environment.deployment)
    return { kind: "deployment", value: environment.deployment };
  return null;
}

export function environmentOf(agent, name) {
  return (agent?.environments || []).find((env) => env?.name === name) || null;
}

/** "prod holds deployment dep-…." / "dev holds Observe project p-…." */
export function occupantSentence(envName, occupant) {
  if (!occupant) return null;
  return occupant.kind === "deployment"
    ? `${envName} holds deployment ${occupant.value}.`
    : `${envName} holds Observe project ${occupant.value}.`;
}

/** Replace one agent in a cached list by the server's answer for it. */
export function withAgent(agents, answer) {
  if (!Array.isArray(agents) || !answer?.id) return agents;
  const rest = agents.filter((agent) => agent.id !== answer.id);
  return [answer, ...rest];
}
