import { create } from "src/utils/zustand";
import { createJSONStorage, devtools, persist } from "zustand/middleware";
import { CURRENT_ENVIRONMENT } from "src/config-global";

// The agent version picked for an environment, keyed by environment id. UI
// only: nothing can attach an agent version to an environment on the server
// yet (UI_ONLY_FEATURES.connectAgent), so the pick lives in this browser.
export const useEnvironmentAgentStore = create(
  devtools(
    persist(
      (set, get, store) => ({
        picks: {},

        // pick: { agentId, name, versionId, versionLabel, source }
        pickAgent: (envId, pick) =>
          set(
            (s) => ({ picks: { ...s.picks, [envId]: pick } }),
            false,
            "pickAgent",
          ),

        reset: () => set(store.getInitialState(), false, "reset"),
      }),
      {
        name: "simulate-environment-agents",
        storage: createJSONStorage(() => localStorage),
        partialize: (state) => ({ picks: state.picks }),
      },
    ),
    {
      name: "SimulateEnvironmentAgentStore",
      enabled: CURRENT_ENVIRONMENT !== "production",
    },
  ),
);
