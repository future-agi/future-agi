import {
  agentRecordPath,
  deploymentRecordPath,
  findAttachment,
} from "./attachModel";
import { refusalAgentId, refusalDeploymentId, refusalOf } from "./refusal";

export const IDEMPOTENCY_CONFLICT_COPY =
  "This request was already used for a different change; try again.";
export const ROLE_FORBIDDEN_COPY = "Only owners and admins can change agents.";

function findHolderAgent(
  error,
  refusal,
  { agents = [], projectId, targetAgentId } = {},
) {
  const agentId = refusalAgentId(error);
  if (agentId) {
    const match = agents.find((agent) => agent?.id === agentId);
    return { id: agentId, name: match?.name || agentId };
  }
  const others = agents.filter((agent) => agent?.id !== targetAgentId);
  const attached = findAttachment(others, projectId);
  if (attached?.agent?.id) {
    return { id: attached.agent.id, name: attached.agent.name };
  }
  if (typeof refusal?.next === "string" && refusal.next) {
    const mentioned = [...others]
      .filter((agent) => agent?.name && refusal.next.includes(agent.name))
      .sort((a, b) => b.name.length - a.name.length)[0];
    if (mentioned?.id) {
      return { id: mentioned.id, name: mentioned.name };
    }
  }
  return null;
}

function isTransientError(error, refusal) {
  if (refusal?.retryable === true) return true;
  const status = error?.status;
  return !status || status >= 500 || status === 429;
}

/**
 * Customer-facing error copy for an agents-attach write failure, read through
 * the shared refusal reader (shared/refusal.js).
 *
 * Returns null when `error` is falsy, else:
 *   { code, cause, next, link: { to, label } | null, retryMode: "same" | "fresh" | "none" }
 */
export function attachErrorCopy(
  error,
  {
    fallbackCause = "Not saved",
    agents = [],
    projectId = null,
    targetAgentId = null,
    deploymentId: contextDeploymentId = null,
  } = {},
) {
  if (!error) return null;
  const refusal = refusalOf(error);
  const code = refusal?.code || error.code || null;

  if (code === "idempotency_required") {
    return {
      code,
      cause: refusal?.cause || "This request is missing an idempotency key.",
      next: refusal?.next || "Try the action again from this page.",
      link: null,
      retryMode: "fresh",
    };
  }

  if (code === "idempotency_conflict") {
    const next =
      refusal?.next && refusal.next !== IDEMPOTENCY_CONFLICT_COPY
        ? refusal.next
        : null;
    return {
      code,
      cause: IDEMPOTENCY_CONFLICT_COPY,
      next,
      link: null,
      retryMode: "fresh",
    };
  }

  if (code === "role_forbidden") {
    return {
      code,
      cause: ROLE_FORBIDDEN_COPY,
      next:
        refusal?.next || "Ask a workspace owner or admin to make this change.",
      link: null,
      retryMode: "none",
    };
  }

  if (code === "environment_taken") {
    const holder = findHolderAgent(error, refusal, {
      agents,
      projectId,
      targetAgentId,
    });
    const fallbackNext = holder
      ? `Remove it from ${holder.name} first, then add it here.`
      : "Remove it from the other agent first, then add it here.";
    return {
      code,
      cause:
        refusal?.cause || "This Observe project is already in another agent.",
      next: refusal?.next || fallbackNext,
      link: holder
        ? { to: agentRecordPath(holder.id), label: `Open ${holder.name}` }
        : null,
      retryMode: "none",
    };
  }

  if (code === "environment_derived") {
    const deploymentId =
      refusalDeploymentId(error) || contextDeploymentId || null;
    const to = deploymentRecordPath(deploymentId);
    return {
      code,
      cause:
        refusal?.cause ||
        "This environment comes from a project deployment's environment label.",
      next:
        refusal?.next ||
        "Open the deployment and change its environment label there.",
      link: to ? { to, label: `Open deployment ${deploymentId}` } : null,
      retryMode: "none",
    };
  }

  if (code === "not_found" || error.status === 404) {
    return {
      code: code || "not_found",
      cause: refusal?.cause || "That agent is not in this workspace.",
      next: refusal?.next || "Reload the agents list and choose again.",
      link: null,
      retryMode: "none",
    };
  }

  if (code === "name_taken") {
    return {
      code,
      cause:
        refusal?.cause ||
        "An agent with that name is already in this workspace.",
      next: refusal?.next || "Choose another name, or pick that agent.",
      link: null,
      retryMode: "none",
    };
  }

  return {
    code,
    cause: refusal?.cause || error.title || fallbackCause,
    next: refusal?.next || error.message || null,
    link: null,
    retryMode: isTransientError(error, refusal) ? "same" : "none",
  };
}
