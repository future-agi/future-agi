/*
  Support desk · multi-channel: the Customer Support Line's scenarios and its
  front desk + three workers, with the surface set to multi.
*/
import { getRows } from "./scenarios";

export const MULTI_ENV_ID = "env-support-multi";
export const MULTI_SOURCE_ENV = "env-voice-support";
const KINDS = ["core", "rules", "traps", "adversarial", "edge"];
const daysAgo = (n) => new Date(Date.now() - n * 86400000).toISOString();

export const multiChannelEnv = (voice) => ({
  ...voice,
  id: MULTI_ENV_ID,
  name: "Support desk · multi-channel",
  surface: "multi",
  tagline: "One task that passes between a front desk and its workers",
  description:
    "The support line with every channel in one run: the front desk takes the request and hands it to the refunds, shipping and escalation workers.",
  official: false,
  adoptedAt: daysAgo(0),
});

export const multiChannelState = (env, voiceEs) => ({
  agent: { ...voiceEs.agent },
  scenarios: KINDS.flatMap((k) => getRows(`${env.id}::${k}`, env)),
  scenarioSource: "templates",
  evals: ["task_success", "policy_adherence"],
  agentVersions: voiceEs.agentVersions?.length
    ? voiceEs.agentVersions
    : [
        {
          id: "agent-v1",
          label: "v1",
          note: "First version connected.",
          reach: "endpoint",
          createdAt: daysAgo(0),
        },
      ],
  ...(voiceEs.credentialRefs && { credentialRefs: voiceEs.credentialRefs }),
  runs: [],
});
