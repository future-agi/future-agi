/* eslint-disable react-refresh/only-export-components */
import React, { createContext, useContext, useMemo } from "react";
import PropTypes from "prop-types";

import { useDeploymentsApi } from "src/sections/omega/deployments/api/DeploymentsApiContext";

import { createHostedAgentsApi } from "./hostedAgentsApi";
import { createLocalRegistry } from "./localRegistry";

const defaults = {
  hosted: createHostedAgentsApi(),
  local: createLocalRegistry(),
  deployments: null,
};
const AgentsApiContext = createContext(defaults);

/**
 * Lets tests supply other clients: `hosted` (createHostedAgentsApi's
 * methods), `local` (createLocalRegistry's) and `deployments` (the
 * Deployments client; only `get` is read, for a deployment's Observe link).
 */
export function AgentsApiProvider({ hosted, local, deployments, children }) {
  const value = useMemo(
    () => ({
      hosted: hosted || defaults.hosted,
      local: local || defaults.local,
      deployments: deployments || null,
    }),
    [hosted, local, deployments],
  );
  return (
    <AgentsApiContext.Provider value={value}>
      {children}
    </AgentsApiContext.Provider>
  );
}

AgentsApiProvider.propTypes = {
  hosted: PropTypes.object,
  local: PropTypes.object,
  deployments: PropTypes.object,
  children: PropTypes.node,
};

/** { hosted, local, deployments }; deployments falls back to the Deployments tab's client. */
export function useAgentsApi() {
  const value = useContext(AgentsApiContext);
  const deployments = useDeploymentsApi();
  return useMemo(
    () => ({ ...value, deployments: value.deployments || deployments }),
    [value, deployments],
  );
}
