/*
  Which way to connect works for an environment: the single source of truth for
  step 1, the RL training page and the trainer key check (plan v2, step 1).

  Read from three facts the workspace already has:
  - env.surface: "voice" or chat;
  - env.testSubject: the agent in this environment, or none;
  - env.source.kind: where that agent came from (github, archive, provider,
    remote, or a tools-only build), with env.connector naming a hosted platform.

  Assumption (plan v2, kept visible): the source kind is read from env.source
  (settings.source) or the connector. If neither says, the screen claims
  nothing and says the key check in step 5 will answer.

  Assumption: the refusal a whole-agent trainer meets on a source-built
  environment (environment_not_found or environment_not_stageable) is read from
  PR 5154/5556, not from running it.
*/
import type { RlRoute } from "./rlTraining.constants";
import type { RlEnv, RlScenario } from "./rlTypes";

export type Fit = "yes" | "no" | "unknown";

export type RouteKind =
  | "practice_world"
  | "tools_world"
  | "agent_from_code"
  | "agent_over_http"
  | "agent_unknown"
  | "voice";

export interface RouteFor {
  kind: RouteKind;
  wholeAgent: Fit;
  modelOnly: Fit;
  recommended: RlRoute | null;
  // The backend code each refused way answers with.
  refusal: Partial<Record<RlRoute, string>>;
  // What the screen says about this environment.
  note: string;
  // Offer "copy this environment without the agent".
  offerCopy: boolean;
}

const CODE_SOURCES = new Set(["github", "archive", "upload", "sdk", "code"]);
const TOOL_SOURCES = new Set(["mcp", "sandbox"]);
const HTTP_SOURCES = new Set(["provider", "remote", "endpoint"]);
const HOSTED_CONNECTORS = new Set(["vapi", "retell", "retell_chat", "bland", "eleven_labs", "livekit", "phone", "endpoint", "http"]);

export const ROUTE_NOTES = Object.freeze({
  practiceWorld: "This is a practice world. Bring your own agent.",
  toolsWorld: "Checked when you make a key in step 5.",
  fromCode: "This environment runs your agent's code, so we run the agent and you host the model.",
  copyHint: "Want to train the whole agent instead? Copy this environment without the agent.",
  overHttp:
    "We can't run this agent ourselves, so we can't swap its model. Copy this environment without the agent to train your whole agent.",
  unknown: "We check this when you make your trainer key.",
  voice: "RL training works with chat agents for now.",
});

export const isVoice = (env: Pick<RlEnv, "surface">) => String(env.surface ?? "").toLowerCase() === "voice";

export function routeFor(env: RlEnv): RouteFor {
  if (isVoice(env)) {
    return {
      kind: "voice",
      wholeAgent: "no",
      modelOnly: "no",
      recommended: null,
      refusal: { whole_agent: "environment_not_chat", model_only: "policy_agent_not_chat" },
      note: ROUTE_NOTES.voice,
      offerCopy: false,
    };
  }
  const kind = String(env.source?.kind ?? "").toLowerCase();
  const connector = String(env.connector ?? "").toLowerCase();

  if (!env.testSubject) {
    if (TOOL_SOURCES.has(kind)) {
      // Whole agent works if every tool can run inside the world; a write tool
      // it can't run blocks it, and only the key check knows.
      return {
        kind: "tools_world",
        wholeAgent: "unknown",
        modelOnly: "no",
        recommended: "whole_agent",
        refusal: { model_only: "policy_agent_not_source" },
        note: ROUTE_NOTES.toolsWorld,
        offerCopy: false,
      };
    }
    return {
      kind: "practice_world",
      wholeAgent: "yes",
      modelOnly: "no",
      recommended: "whole_agent",
      refusal: { model_only: "policy_agent_not_source" },
      note: ROUTE_NOTES.practiceWorld,
      offerCopy: false,
    };
  }

  if (CODE_SOURCES.has(kind)) {
    return {
      kind: "agent_from_code",
      wholeAgent: "no",
      modelOnly: "yes",
      recommended: "model_only",
      refusal: { whole_agent: "environment_not_stageable" },
      note: ROUTE_NOTES.fromCode,
      offerCopy: true,
    };
  }

  if (HTTP_SOURCES.has(kind) || HOSTED_CONNECTORS.has(connector)) {
    return {
      kind: "agent_over_http",
      wholeAgent: "unknown",
      modelOnly: "no",
      recommended: "whole_agent",
      refusal: { model_only: "policy_agent_not_source" },
      note: ROUTE_NOTES.overHttp,
      offerCopy: true,
    };
  }

  // An agent whose source nothing names: claim nothing.
  return {
    kind: "agent_unknown",
    wholeAgent: "unknown",
    modelOnly: "unknown",
    recommended: null,
    refusal: {},
    note: ROUTE_NOTES.unknown,
    offerCopy: false,
  };
}

// The way to connect in use: the user's choice when it can work, else the recommended one.
export function routeInUse(fit: RouteFor, picked: RlRoute | null): RlRoute | null {
  const ok = (r: RlRoute) => (r === "whole_agent" ? fit.wholeAgent : fit.modelOnly) !== "no";
  if (picked && ok(picked)) return picked;
  return fit.recommended;
}

// Scenarios refused on the whole-agent way (extra people, or start from an event).
export function skippedOnWholeAgent(scenarios: RlScenario[]) {
  return scenarios.filter((s) => s.usesActors).length;
}
