/*
  The two seeded browser agents report into their own Observe projects, so
  their production failures reach Error Feed: the endpoint browser agent
  (Browser ops) and the computer-use agent on the Acme Admin console
  (Billing console). Set once per stored copy, after the agents exist; an
  agent whose tracing someone already set is left as it is.
*/
const PROJECT_OF_ENV = {
  "env-browser": "browser-ops",
  "env-billing-console": "billing-console",
};

export const withBrowserTracing = (state) => {
  if (!state?.byEnv || state.browserTracing) return state;
  const byEnv = { ...state.byEnv };
  Object.entries(PROJECT_OF_ENV).forEach(([envId, project]) => {
    const es = byEnv[envId];
    const a = es?.agent;
    if (!a || a.values?.observability) return;
    const since = a.connectedAt || new Date().toISOString();
    byEnv[envId] = {
      ...es,
      agent: {
        ...a,
        values: {
          ...(a.values || {}),
          observability: { on: true, since, project },
        },
      },
    };
  });
  return { ...state, browserTracing: true, byEnv };
};
