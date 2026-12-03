/*
  Sample data for two run views: Deep Research with a connected MCP agent
  (tool call log) and a multi-channel support desk (participants strip).
  Added once per stored copy — `sampleRunViews` marks it done, so an
  environment someone removes stays removed.
*/
import { MCP_ENV_ID, mcpEnvironment, mcpEnvState } from "./sampleMcpAgent";
import {
  MULTI_ENV_ID,
  MULTI_SOURCE_ENV,
  multiChannelEnv,
  multiChannelState,
} from "./multiChannelEnv";

export const withSampleRunViews = (state) => {
  if (!state?.byEnv || state.sampleRunViews) return state;
  const mine = state.myEnvironments || [];
  const has = (id) => mine.some((e) => e.id === id);
  const added = [];
  const byEnv = { ...state.byEnv };
  try {
    if (!has(MCP_ENV_ID) && !byEnv[MCP_ENV_ID]) {
      const env = mcpEnvironment();
      added.push(env);
      byEnv[env.id] = mcpEnvState(env);
    }
    const voice = mine.find((e) => e.id === MULTI_SOURCE_ENV);
    const voiceEs = byEnv[MULTI_SOURCE_ENV];
    if (voice && voiceEs?.agent && !has(MULTI_ENV_ID)) {
      const env = multiChannelEnv(voice);
      added.push(env);
      byEnv[env.id] = multiChannelState(env, voiceEs);
    }
  } catch (err) {
    // eslint-disable-next-line no-console
    console.warn("[store] sample run views skipped", err);
    return state;
  }
  return {
    ...state,
    sampleRunViews: true,
    myEnvironments: [...mine, ...added],
    byEnv,
  };
};
