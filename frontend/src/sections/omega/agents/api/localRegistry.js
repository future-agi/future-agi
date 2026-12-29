import {
  readActiveConnection,
  readSavedConnections,
} from "src/sections/omega/studio/saved-connections";
import { normalizeStudioServer } from "src/sections/omega/studio/connect-link";

import { isAgentId } from "./hostedAgentsApi";
import {
  AGENTS_REFUSAL,
  BRIDGE_TIMEOUT_MS,
  StudioBridgeAnswer,
  createStudioAgentsBridge,
  createStudioFrameHost,
  parseStudioAgentListItem,
} from "./studioBridge";

/**
 * Local agents: the agents of the Omega server the person connected in the
 * Studio tab, read through the embedded Studio frame (FA-AGENTS-BRIDGE-SPEC-r1,
 * studioBridge.js). The Studio key stays inside that frame: this page never
 * calls the local server and never reads, stores or sends a key.
 *
 * The server is the Studio tab's own (read-only): the one this browser tab
 * shows, else the newest saved connection. Studio answers `list` and `get`
 * only; it filters nothing, so the list filters (owner, type, status) are
 * applied here, as the serve route would apply them. Runs are not on the
 * bridge: a local agent's runs are read in Studio.
 */
export const LOCAL_PROBLEM = Object.freeze({
  /** No Omega server was ever connected in the Studio tab. */
  notConnected: "not-connected",
  /** What this page cannot read from here (a local agent's runs). */
  needsStudio: "needs-studio",
  /** Studio does not trust this page's origin (STUDIO_EMBED_ORIGIN_REFUSED). */
  originRefused: "origin-refused",
  /** Studio still had no key when the wait ran out (STUDIO_EMBED_NOT_READY). */
  notReady: "not-ready",
  /** Studio could not read its server, or never opened (AGENTS_UNAVAILABLE, timeout). */
  unavailable: "unavailable",
  /** Studio is there and does not know the question: this Omega cannot share its agents. */
  notShared: "not-shared",
  /** No such agent (STUDIO_EMBED_AGENT_NOT_FOUND, or not an agent id). */
  notFound: "not-found",
  /** Any other refusal or a malformed answer. */
  failed: "failed",
});

export class LocalRegistryError extends Error {
  constructor(kind, { status = null, code = null } = {}) {
    super(`Local agent registry: ${kind}`);
    this.name = "LocalRegistryError";
    this.kind = kind;
    this.status = status;
    this.code = code;
  }
}

/** The connected Omega server's URL, or null. Never writes Studio's storage. */
export function connectedServer() {
  return readActiveConnection() || readSavedConnections()[0]?.url || null;
}

const KIND_OF_REFUSAL = {
  [AGENTS_REFUSAL.originRefused]: LOCAL_PROBLEM.originRefused,
  [AGENTS_REFUSAL.notReady]: LOCAL_PROBLEM.notReady,
  [AGENTS_REFUSAL.agentNotFound]: LOCAL_PROBLEM.notFound,
  [AGENTS_REFUSAL.agentsUnavailable]: LOCAL_PROBLEM.unavailable,
};

function registryError(error) {
  if (!(error instanceof StudioBridgeAnswer)) return error;
  if (error.outcome === "timeout")
    return new LocalRegistryError(LOCAL_PROBLEM.unavailable);
  if (error.outcome === "unanswered")
    return new LocalRegistryError(LOCAL_PROBLEM.notShared);
  if (error.outcome === "not-ready")
    return new LocalRegistryError(LOCAL_PROBLEM.notReady, { code: error.code });
  if (error.outcome === "refused")
    return new LocalRegistryError(
      KIND_OF_REFUSAL[error.code] || LOCAL_PROBLEM.failed,
      { code: error.code },
    );
  return new LocalRegistryError(LOCAL_PROBLEM.failed);
}

const hasStatus = (agent, status) =>
  agent.environments.some((env) => env.status === status);

/** The serve route's filters, applied to Studio's list. */
export function filterAgents(agents, { owner, type, status } = {}) {
  return agents.filter(
    (agent) =>
      (!owner ||
        (owner === "none"
          ? !agent.owner?.display
          : agent.owner?.display === owner)) &&
      (!type || agent.type === type) &&
      (!status || hasStatus(agent, status)),
  );
}

/**
 * @param {{
 *   server?: () => string | null,
 *   frames?: ReturnType<typeof createStudioFrameHost>,
 *   hostWindow?: Window,
 *   timeoutMs?: number,
 * }} [deps]
 */
export function createLocalRegistry({
  server = connectedServer,
  hostWindow = globalThis.window,
  frames = createStudioFrameHost({ hostWindow }),
  timeoutMs = BRIDGE_TIMEOUT_MS,
} = {}) {
  const bridge = createStudioAgentsBridge({ frames, hostWindow, timeoutMs });

  function connection() {
    const url = server();
    return url ? normalizeStudioServer(url) : null;
  }

  async function ask(run) {
    const target = connection();
    if (!target) throw new LocalRegistryError(LOCAL_PROBLEM.notConnected);
    // Held for the request, so a frame mounted only for it goes with it.
    const release = frames.hold(target);
    try {
      return await run(target);
    } catch (error) {
      throw registryError(error);
    } finally {
      release();
    }
  }

  return {
    /** The server these reads go to, or null when none is connected. */
    server,
    /**
     * Keep the bridge frame mounted while a page is open; returns the release.
     * With no connection there is nothing to mount.
     */
    attach() {
      const target = connection();
      return target ? frames.hold(target) : () => {};
    },
    /** -> StudioAgentListItem[] */
    list: (filters, { signal } = {}) =>
      ask(async (target) => {
        const answer = await bridge.list(target, { signal });
        if (!Array.isArray(answer.agents))
          throw new LocalRegistryError(LOCAL_PROBLEM.failed);
        const agents = answer.agents
          .map((item) => parseStudioAgentListItem(item, isAgentId))
          .filter(Boolean);
        return filterAgents(agents, filters);
      }),
    /** -> StudioAgentListItem */
    get: async (id, { signal } = {}) => {
      // Only a real agent id is ever sent.
      if (!isAgentId(id)) throw new LocalRegistryError(LOCAL_PROBLEM.notFound);
      return ask(async (target) => {
        const answer = await bridge.get(target, id, { signal });
        const agent = parseStudioAgentListItem(answer.agent, isAgentId);
        if (!agent || agent.id !== id)
          throw new LocalRegistryError(LOCAL_PROBLEM.failed);
        return agent;
      });
    },
    /** A local agent's runs are read in Studio, not through the bridge. */
    runs: async () => {
      if (!connection())
        throw new LocalRegistryError(LOCAL_PROBLEM.notConnected);
      throw new LocalRegistryError(LOCAL_PROBLEM.needsStudio);
    },
  };
}
