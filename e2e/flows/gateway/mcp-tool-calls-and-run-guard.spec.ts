import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: verifies the MCP tool-call log explorer, export, and run-guard
// routes and error boundaries via actor.api.
const TOOL_CALLS_LIST = '/agentcc/mcp/tool-calls/';
const TOOL_CALLS_EXPORT = '/agentcc/mcp/tool-calls/export/';
const toolCallDetail = (pk: number) => `/agentcc/mcp/tool-calls/${pk}/`;
const runGuard = (runId: string) =>
  `/agentcc/mcp/runs/${encodeURIComponent(runId)}/guard/`;

test(
  'GW-E2E-044: MCP tool-call log API, export, and run-guard enforce contract and error boundaries',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'GW-E2E-044',
      area: 'gateway',
      userGoal:
        'A gateway admin queries paginated MCP tool calls, validates export and filter boundaries, and gets org-scoped 404s for unknown tool calls and runs',
      steps: [
        'list MCP tool calls via /agentcc/mcp/tool-calls/?limit=10',
        'submit an invalid billing_mode filter to /agentcc/mcp/tool-calls/',
        'request a non-existent tool-call detail via /agentcc/mcp/tool-calls/{pk}/',
        'request an export for a non-existent run_id via /agentcc/mcp/tool-calls/export/',
        'query run-guard state for an unknown run_id via /agentcc/mcp/runs/{run_id}/guard/',
      ],
      backendChecks: [
        'GET /agentcc/mcp/tool-calls/?limit=10 returns HTTP 200 with a results array',
        'GET /agentcc/mcp/tool-calls/?billing_mode=invalid returns HTTP 400',
        'GET /agentcc/mcp/tool-calls/{unknown}/ returns HTTP 404',
        'GET /agentcc/mcp/tool-calls/export/?run_id={unknown} returns HTTP 400 export_empty',
        'GET /agentcc/mcp/runs/{unknown}/guard/ returns HTTP 404 for a run absent from the org',
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    const unknownRun = `e2e-missing-run-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const listed = await actor.api.get<{ results: unknown[] }>(TOOL_CALLS_LIST, {
      limit: 10,
    });
    expect(Array.isArray(listed.results)).toBe(true);

    const badFilter = await actor.api.request('get', TOOL_CALLS_LIST, {
      params: { billing_mode: 'invalid' },
    });
    expect(badFilter.status).toBe(400);

    const missingDetail = await actor.api.request('get', toolCallDetail(999_999_999));
    expect(missingDetail.status).toBe(404);

    const emptyExport = await actor.api.request('get', TOOL_CALLS_EXPORT, {
      params: { run_id: unknownRun, export_format: 'csv' },
    });
    expect(emptyExport.status).toBe(400);

    const missingGuard = await actor.api.request('get', runGuard(unknownRun));
    expect(missingGuard.status).toBe(404);
  },
);
