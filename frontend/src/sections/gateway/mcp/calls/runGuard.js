// A run's guard on MCP > Tool calls (RunGuardControl): its query key, the
// line a Member reads beside the disabled actions, and the run ids the
// gateway accepts.

export const RUN_GUARD_QUERY_KEY = "agentcc-mcp-run-guard";

export const RUN_GUARD_ADMIN_ONLY =
  "Only an Owner or Admin can stop or resume a run. Ask an Owner or Admin of this organization.";

// The run ids the gateway accepts (models.ValidAgentID): 1 to 128 of
// letters, digits and . _ : @ / -. Anything else is a 400, so it is not read.
const RUN_ID_RE = /^[A-Za-z0-9._:@/-]{1,128}$/;

export const isRunId = (value) =>
  typeof value === "string" && RUN_ID_RE.test(value);
