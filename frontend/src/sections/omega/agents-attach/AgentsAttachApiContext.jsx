import React, { createContext, useContext } from "react";
import PropTypes from "prop-types";

const AgentsAttachApiContext = createContext(null);

// The app's client loads with the Omega transport on its first request, so
// the Observe page does not carry that code until an agent read is made.
const loadDefault = () =>
  import("./agentsAttachApi").then((module) => module.defaultAgentsAttachApi());

const lazyAgentsAttachApi = Object.freeze({
  list: (...args) => loadDefault().then((api) => api.list(...args)),
  create: (...args) => loadDefault().then((api) => api.create(...args)),
  attach: (...args) => loadDefault().then((api) => api.attach(...args)),
  attachDeployment: (...args) =>
    loadDefault().then((api) => api.attachDeployment(...args)),
  clear: (...args) => loadDefault().then((api) => api.clear(...args)),
});

/** Tests and the mock harness hand the header a client over a fake network. */
export function AgentsAttachApiProvider({ api, children }) {
  return (
    <AgentsAttachApiContext.Provider value={api}>
      {children}
    </AgentsAttachApiContext.Provider>
  );
}

AgentsAttachApiProvider.propTypes = {
  api: PropTypes.object.isRequired,
  children: PropTypes.node,
};

export function useAgentsAttachApi() {
  return useContext(AgentsAttachApiContext) || lazyAgentsAttachApi;
}
