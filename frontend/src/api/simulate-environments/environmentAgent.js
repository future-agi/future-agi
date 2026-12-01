import { useEnvironmentAgentStore } from "src/sections/simulate/environments/store/useEnvironmentAgentStore";

// The agent version an environment tests, as picked in Connect agent. UI only
// (UI_ONLY_FEATURES.connectAgent): once the backend can attach an agent
// version, `connect` posts it as a mutation and the environment detail sends
// it back as the test subject, replacing the pick kept here.
export const useEnvironmentAgentPick = (envId) =>
  useEnvironmentAgentStore((s) => (envId && s.picks[envId]) || null);

export const useConnectEnvironmentAgent = (envId) => ({
  connect: (pick) => useEnvironmentAgentStore.getState().pickAgent(envId, pick),
  isPending: false,
});
