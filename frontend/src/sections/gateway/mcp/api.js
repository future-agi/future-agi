// The MCP console's tool-call log, credential vault, probe and server
// registry paths, built by the endpoint registry from the generated API
// contract (agentcc/urls_mcp_toolcalls.py, urls_mcp_credentials.py and
// urls_mcp_registry.py serve them).
import { uncontractedApiPath } from "src/api/contracts/api-surface";
import axios, { endpoints } from "src/utils/axios";

const gw = endpoints.gateway;

export const MCP_API = Object.freeze({
  toolCalls: gw.mcpToolCalls,
  toolCallsExport: gw.mcpToolCallsExport,
  siemDestinations: gw.siemDestinations,
  siemTestConnection: gw.siemTestConnection,
  siemDestination: (id) => gw.siemDestination(id),
  siemDeliveries: gw.siemDeliveries,
  siemRetryDelivery: (id) => gw.siemRetryDelivery(id),
  siemDiscardDelivery: (id) => gw.siemDiscardDelivery(id),
  toolCall: (id) => gw.mcpToolCall(id),
  credentials: gw.mcpCredentials,
  credential: (id) => gw.mcpCredential(id),
  rotateCredential: (id) => gw.mcpRotateCredential(id),
  probe: gw.mcpProbe,
  registry: gw.mcpRegistry,
  registryEntry: (id) => gw.mcpRegistryEntry(id),
});

// The message a failed request should show: the API's own, else axios'.
export function apiErrorMessage(error, fallback) {
  const data = error?.response?.data;
  const fromApi =
    (typeof data?.result === "string" && data.result) ||
    (typeof data?.message === "string" && data.message) ||
    (typeof data?.detail === "string" && data.detail) ||
    (typeof data?.error === "string" && data.error);
  if (fromApi) return fromApi;
  if (error?.response?.status === 403) {
    return "Only an organization owner or admin can change this.";
  }
  return error?.message || fallback;
}

// A run's guard (agentcc/urls_mcp_toolcalls.py: mcp/runs/<run_id>/guard/,
// stop/ and resume/), which the gateway keys by the org and the run id. Each
// answers the run's state: stopped, stop_reason, calls, max_calls, on_breach
// and paused. Owner or Admin only; another organization's run is a 404.
// Browsers collapse whole dot segments, including %2E. The product routes
// accept noncolliding aliases for these two IDs.
const runPathParam = (runId) =>
  runId === "." || runId === ".." ? `~${runId}` : runId;

export const MCP_RUN_API = Object.freeze({
  guard: (runId) =>
    uncontractedApiPath("/agentcc/mcp/runs/{run_id}/guard/", {
      run_id: runPathParam(runId),
    }),
  stop: (runId) =>
    uncontractedApiPath("/agentcc/mcp/runs/{run_id}/stop/", {
      run_id: runPathParam(runId),
    }),
  resume: (runId) =>
    uncontractedApiPath("/agentcc/mcp/runs/{run_id}/resume/", {
      run_id: runPathParam(runId),
    }),
});

// The run state out of the console's {status, result} envelope, or the
// gateway's JSON as it is when a view returns it unwrapped.
function runGuardFrom(data) {
  return data && typeof data.result === "object" && data.result !== null
    ? data.result
    : data;
}

export async function getRunGuard(runId, { signal } = {}) {
  const { data } = await axios.get(MCP_RUN_API.guard(runId), { signal });
  return runGuardFrom(data);
}

// No reason sends an empty body, so the gateway records stopped_by_admin.
export async function stopRun(runId, reason) {
  const { data } = await axios.post(
    MCP_RUN_API.stop(runId),
    reason ? { reason } : {},
  );
  return runGuardFrom(data);
}

export async function resumeRun(runId) {
  const { data } = await axios.post(MCP_RUN_API.resume(runId));
  return runGuardFrom(data);
}
