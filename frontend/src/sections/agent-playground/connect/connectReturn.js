import { CONNECTED_AGENTS_PATH } from "../agentsTabs";

// An environment's Connect agent can send someone here to connect a new
// agent; once it's saved they go back there with it picked. Kept for this tab
// only, so it survives the GitHub app install round trip.
const KEY = "agents.connect.returnTo";
// Only an environment page, so the link can't send anyone elsewhere.
const ENVIRONMENT_PAGE = /^\/dashboard\/simulate\/environments\/[\w-]+$/;

export const PICK_AGENT_PARAM = "connectAgent";

export function rememberConnectReturn(returnTo) {
  try {
    if (returnTo && ENVIRONMENT_PAGE.test(returnTo))
      sessionStorage.setItem(KEY, returnTo);
  } catch {
    // Storage blocked: the flow ends on the agent's page as it does from Agents.
  }
}

// A fresh visit to New agent (not mid-flow) starts without a way back.
export function forgetConnectReturn() {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // Nothing kept.
  }
}

// Where a connect flow goes once the agent is saved.
export function afterConnectPath(agentId) {
  let back = null;
  try {
    back = sessionStorage.getItem(KEY);
    sessionStorage.removeItem(KEY);
  } catch {
    back = null;
  }
  if (!agentId) return CONNECTED_AGENTS_PATH;
  return back
    ? `${back}?${new URLSearchParams({ [PICK_AGENT_PARAM]: agentId })}`
    : `${CONNECTED_AGENTS_PATH}/${agentId}/overview`;
}
