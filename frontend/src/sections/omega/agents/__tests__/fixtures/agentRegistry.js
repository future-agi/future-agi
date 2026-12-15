// THE mock for the agent registry (one fixtures file for this slice).
//
// Hosted: EE's /omega/api/workspace/agents routes are not live yet
// (omega-console builds them as one EE backend slice); these answers follow
// PROTO-1275-1276.md (packages/studio-protocol/src/agent-registry.ts, OME-1276)
// field for field, plus the D6 steer: an environment may be an Observe project
// (`source: "observe"`, `observeProjectId`, no deployment).
// Local: Core's serve routes (GET /studio/v1/agents, /studio/v1/agents/{id},
// /studio/v1/runs?agentId=) as `omega serve` answers them.
//
// The pages never import this file: tests hand these answers to the real
// clients (or to fakes with the clients' method names). Deleting the mock
// wiring is deleting this file and the tests' use of it.
import { vi } from "vitest";

import { OMEGA_STATE, OmegaError } from "src/sections/omega/shared";

import { LOCAL_PROBLEM, LocalRegistryError } from "../../api/localRegistry";

// A fixed clock so screenshots and text assertions never drift.
export const NOW = Date.parse("2026-11-30T12:00:00.000Z");
const at = (minutesAgo) => new Date(NOW - minutesAgo * 60_000).toISOString();

const none = (name) => ({
  name,
  deployment: null,
  source: null,
  status: "none",
  observeProjectId: null,
});

export const HOSTED_DEPLOYMENT_ID = "dep-0123456789abcdef";
export const STAGING_DEPLOYMENT_ID = "dep-89abcdef01234567";
export const OBSERVE_PROJECT_ID = "6f1c2d3e-4a5b-4c6d-8e9f-0a1b2c3d4e5f";
export const DEPLOYMENT_OBSERVE_PROJECT_ID =
  "0d9e8f7a-6b5c-4d3e-9f1a-2b3c4d5e6f70";

/** A hosted agent with two deployed environments. */
export const supportTriage = {
  id: "agt_01JDX4Q8Z6M2N5P7R9S3T4V6W8",
  name: "support-triage",
  owner: { kind: "user", display: "Priya Shah" },
  type: "workflow",
  project: "support-bot",
  environments: [
    none("local"),
    none("dev"),
    {
      name: "staging",
      deployment: STAGING_DEPLOYMENT_ID,
      source: "hosted",
      status: "deploying",
      observeProjectId: null,
    },
    {
      name: "prod",
      deployment: HOSTED_DEPLOYMENT_ID,
      source: "hosted",
      status: "live",
      observeProjectId: null,
    },
  ],
  createdAt: at(60 * 24 * 9),
  updatedAt: at(5),
  activity: {
    lastRunAt: at(4),
    runs24h: 1240,
    failed24h: 18,
    costUsd24h: 3.42,
  },
};

/** A hosted agent with no owner, an Observe-only environment and no spend. */
export const invoiceReader = {
  id: "agt_01JDX4R0A1B2C3D4E5F6G7H8J9",
  name: "invoice-reader",
  owner: null,
  type: "graph",
  project: "finance-ops",
  environments: [
    none("local"),
    {
      name: "dev",
      deployment: null,
      source: "observe",
      status: "live",
      observeProjectId: OBSERVE_PROJECT_ID,
    },
    none("staging"),
    {
      name: "prod",
      deployment: "dep-fedcba9876543210",
      source: "hosted",
      status: "failed",
      observeProjectId: null,
    },
  ],
  createdAt: at(60 * 24 * 30),
  updatedAt: at(60 * 3),
  activity: {
    lastRunAt: at(60 * 2),
    runs24h: 40,
    failed24h: 12,
    costUsd24h: null,
  },
};

/** A local agent running in Docker on the connected Omega server. */
export const researchAssistant = {
  id: "agt_01JDX4S9K8M7N6P5Q4R3S2T1V0",
  name: "research-assistant",
  owner: { kind: "git", display: "Ana Ruiz" },
  type: "chat",
  project: "research",
  environments: [
    {
      name: "local",
      deployment: "research-assistant",
      source: "local-docker",
      status: "live",
      observeProjectId: null,
    },
    none("dev"),
    none("staging"),
    none("prod"),
  ],
  createdAt: at(60 * 24 * 2),
  updatedAt: at(30),
  activity: {
    lastRunAt: at(25),
    runs24h: 32,
    failed24h: 2,
    costUsd24h: 0.11,
  },
};

/** A local agent that has never run. */
export const nightlyReport = {
  id: "agt_01JDX4T2W3X4Y5Z6A7B8C9D0E1",
  name: "nightly-report",
  owner: null,
  type: "script",
  project: "reports",
  environments: [none("local"), none("dev"), none("staging"), none("prod")],
  createdAt: at(60 * 24 * 20),
  updatedAt: at(60 * 24 * 6),
  activity: {
    lastRunAt: null,
    runs24h: 0,
    failed24h: 0,
    costUsd24h: null,
  },
};

/** GET /omega/api/workspace/agents -> StudioAgentList (newest updatedAt first). */
export const hostedList = { agents: [supportTriage, invoiceReader] };
/** GET /studio/v1/agents -> StudioAgentList (newest updatedAt first). */
export const localList = { agents: [researchAssistant, nightlyReport] };

/** GET /studio/v1/runs?agentId=<research-assistant> -> the run list, filtered. */
export const localRuns = {
  runs: [
    {
      id: "run_01JDX5A1B2C3D4E5F6G7H8J9K0",
      agentId: researchAssistant.id,
      entry: "chat",
      status: "succeeded",
      startedAt: at(25),
      endedAt: at(24),
    },
    {
      id: "run_01JDX5B2C3D4E5F6G7H8J9K0M1",
      agentId: researchAssistant.id,
      entry: "chat",
      status: "failed",
      startedAt: at(90),
      endedAt: at(89),
    },
  ],
};

/** The deployment detail fields the record page reads (its Observe link). */
export function deploymentWithObserve(
  id,
  projectId = DEPLOYMENT_OBSERVE_PROJECT_ID,
) {
  return {
    id,
    name: "support-triage",
    status: "live",
    observe: {
      link: "linked",
      projectId,
      projectName: "support-triage",
    },
  };
}

/** The refusal envelope every hosted route uses (EE detail.refusal). */
export const refusal = (code, overrides = {}, detail = {}) => {
  const { cause = `The request was refused: ${code}.`, ...rest } = overrides;
  return {
    schemaVersion: 1,
    error: {
      code,
      message: cause,
      detail: {
        ...detail,
        refusal: {
          kind: "refused",
          code,
          cause,
          next: "Try again later.",
          retryable: true,
          ...rest,
        },
      },
    },
  };
};

export const notFoundError = () =>
  new OmegaError({
    state: OMEGA_STATE.NOT_FOUND,
    status: 404,
    code: "not_found",
  });

export const unavailableError = () =>
  new OmegaError({ state: OMEGA_STATE.UNAVAILABLE, status: 503 });

export const localError = (kind = LOCAL_PROBLEM.failed, status = null) =>
  new LocalRegistryError(kind, { status });

const byId = (list) => new Map(list.agents.map((agent) => [agent.id, agent]));

/** A fake hosted client (createHostedAgentsApi's method names). */
export function fakeHosted(overrides = {}) {
  const agents = byId(hostedList);
  return {
    list: vi.fn(async () => hostedList.agents),
    get: vi.fn(async (id) => {
      if (!agents.has(id)) throw notFoundError();
      return agents.get(id);
    }),
    ...overrides,
  };
}

/** A fake local registry (createLocalRegistry's method names), connected. */
export function fakeLocal(overrides = {}) {
  const agents = byId(localList);
  return {
    server: vi.fn(() => "http://127.0.0.1:4191"),
    list: vi.fn(async () => localList.agents),
    get: vi.fn(async (id) => {
      if (!agents.has(id)) throw localError(LOCAL_PROBLEM.notFound, 404);
      return agents.get(id);
    }),
    runs: vi.fn(async () => localRuns.runs),
    ...overrides,
  };
}

/** No Omega server connected in the Studio tab. */
export function disconnectedLocal() {
  const fail = async () => {
    throw localError(LOCAL_PROBLEM.notConnected);
  };
  return fakeLocal({
    server: vi.fn(() => null),
    list: vi.fn(fail),
    get: vi.fn(fail),
    runs: vi.fn(fail),
  });
}

/** A fake deployments client: only `get` (the deployment's Observe link). */
export function fakeDeployments(overrides = {}) {
  return {
    get: vi.fn(async (id) => deploymentWithObserve(id)),
    ...overrides,
  };
}
