/*
  Environment templates: a saved environment you start new ones from.

  Saving takes a snapshot — the world, tools, rules, scenarios and
  evaluations as the saved version stands — so later edits to the source
  don't change it. Using one adopts a new environment from that snapshot for
  an agent. The carried/dropped split is shared with Make a copy.
*/
import {
  currentEnvVersion,
  environmentVersions,
  scenariosInSet,
} from "./versions";
import { worldToolsFor } from "./toolFit";

/** Who sees a saved template: the demo workspace. */
export const TEMPLATE_WORKSPACE = "Default Workspace";
export const TEMPLATE_AUTHOR = "Vel";

/** What a copy leaves behind: history stays with the source. */
const HISTORY_KEYS = [
  "runs",
  "releases",
  "optimizations",
  "previousAgents",
  "unsavedEnvChanges",
  "envVersions",
  "activeEnvVersion",
  "lockedRelease",
  "releaseChecks",
  "rlKeys",
  "rlSessions",
  "rlTestRuns",
  "rlTries",
  "rlBaseline",
  "rlVary",
  "rlLockHistory",
  "rlCancelledAt",
  "rlSplitMoves",
  "rlReward",
  "rlToolFormat",
];

/** The environment state a copy or a template carries: everything but runs and history. */
export const carriedEnvState = (envState = {}) => {
  const carried = { ...envState };
  HISTORY_KEYS.forEach((k) => delete carried[k]);
  return carried;
};

/** A template also leaves the agent behind. */
const AGENT_KEYS = [
  "agent",
  "agentVersions",
  "additionalAgents",
  "activeAgentId",
  "activeAgentVersion",
  "agentVersionPinned",
];

const clone = (v) => (v === undefined ? v : JSON.parse(JSON.stringify(v)));

/** A fresh sandbox for a copied twin: its own endpoints, no traffic yet. */
export const freshTwin = (twin, envId, now) =>
  twin
    ? {
        ...twin,
        endpoints: Object.fromEntries(
          (twin.services || []).map((sId) => [
            sId,
            `https://${sId}.sandbox.futureagi.com/e/${envId.slice(-6)}`,
          ]),
        ),
        activity: Object.fromEntries(
          (twin.services || []).map((sId) => [
            sId,
            { requests: 0, failures: 0 },
          ]),
        ),
        provisionedAt: now,
      }
    : null;

/** The task type a world is for: voice, chat, coding or computer. */
export const templateTypeOf = (surface) =>
  surface === "voice"
    ? "voice"
    : surface === "cli"
      ? "coding"
      : ["browser", "computer", "sim"].includes(surface)
        ? "computer"
        : "chat";

export const TEMPLATE_TYPE_LABEL = {
  voice: "Voice",
  chat: "Chat",
  coding: "Coding",
  computer: "Computer use",
};

/* The scenarios in the saved set — the count Overview and the header show. */
const liveScenarios = (envState, label) => scenariosInSet(envState, label);

/** What a template holds, counted from the environment's saved version. */
export const templateCountsOf = (env, envState) => {
  const label = currentEnvVersion(env, envState)?.label;
  return {
    tools: worldToolsFor(env, envState, label).length,
    rules: (env?.rules || []).length,
    scenarios: liveScenarios(envState, label).length,
    evals: (envState?.evals || []).length,
  };
};

/** True when the environment has a saved version to take a template from. */
export const canSaveTemplate = (env, envState) =>
  !env?.buildProgress && environmentVersions(env, envState).length > 0;

/** The template this environment already made, if any. */
export const templateOfEnv = (templates = [], envId) =>
  templates.find((t) => t.from?.envId === envId) || null;

/**
 * The template record for an environment as it is saved now. `previous`
 * is the template it updates: same id, next version.
 */
export const buildTemplate = ({
  env,
  envState,
  name,
  description = "",
  previous = null,
  now = new Date().toISOString(),
}) => {
  const label = currentEnvVersion(env, envState)?.label || "v1";
  const tools = worldToolsFor(env, envState, label);
  /* The source's own save-as-template wish stays with it: an environment
     started from this template must not make a template of itself. */
  const {
    id,
    adoptedAt,
    buildProgress,
    forkedFrom,
    copyOf,
    custom,
    saveAsTemplate,
    templateAuto,
    ...meta
  } = env;
  const carried = carriedEnvState(envState);
  AGENT_KEYS.forEach((k) => delete carried[k]);
  return {
    id:
      previous?.id ||
      `tpl-${Math.random().toString(36).slice(2, 8)}${Date.now().toString(36).slice(-3)}`,
    name: name.trim() || env.name,
    description: description.trim(),
    version: (previous?.version || 0) + 1,
    savedAt: now,
    savedBy: TEMPLATE_AUTHOR,
    from: { envId: env.id, envName: env.name, version: label },
    surface: env.surface || null,
    type: templateTypeOf(env.surface),
    counts: templateCountsOf(env, envState),
    snapshot: clone({
      env: { ...meta, tools },
      envState: carried,
    }),
  };
};

/** "2 Dec" */
export const shortDate = (iso) =>
  new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short" });

/** "12 scenarios · 3 evaluations" */
export const countsLine = (c = {}) =>
  `${c.scenarios || 0} scenario${c.scenarios === 1 ? "" : "s"} · ${c.evals || 0} evaluation${c.evals === 1 ? "" : "s"}`;

/**
 * The environment a template starts for an agent: the env record to adopt
 * and the state patch that fills it. The agent itself is connected after.
 */
export const environmentFromTemplate = ({
  template,
  envId,
  name,
  now = new Date().toISOString(),
}) => {
  const snap = clone(template.snapshot);
  const env = {
    ...snap.env,
    id: envId,
    name,
    custom: true,
    copyOf: {
      kind: "template",
      templateId: template.id,
      templateName: template.name,
      version: template.version,
    },
  };
  const state = snap.envState;
  const patch = {
    ...state,
    twinBacking: freshTwin(template.snapshot.envState?.twinBacking, envId, now),
    envVersions: [
      {
        id: `${envId}-v1`,
        label: "v1",
        createdAt: now,
        note: `From template ${template.name} v${template.version}.`,
        scenarios: template.counts?.scenarios ?? liveScenarios(state).length,
        changed: [],
        tools: snap.env.tools || [],
      },
    ],
    activeEnvVersion: "v1",
    scenarios: (state.scenarios || []).map((sc) =>
      sc.addedInEnv ? { ...sc, addedInEnv: "v1", provedAgainst: "v1" } : sc,
    ),
    seededFromTemplate: false,
    agent: null,
    agentVersions: [],
  };
  return { env, patch };
};
