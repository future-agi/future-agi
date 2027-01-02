import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { UNLISTED_TOOLS, mcpSession } from '../../lib/mcp-client';

// futureagi/mcp_server/catalog/tools.yaml: the legacy simulation tools this catalog retired.
const RETIRED_TOOLS = [
  'create_agent_version', 'list_scenarios', 'get_scenario', 'create_scenario',
  'update_scenario', 'list_simulation_tests', 'get_simulation_test', 'create_simulation_test',
  'run_simulation', 'get_test_execution', 'get_test_execution_analytics',
];
// futureagi/mcp_server/catalog/tools.yaml: the versioned agent, environment and run tools.
const VERSIONED_TOOLS = [
  'change_agent_version', 'get_build_preflight', 'create_environment_build', 'list_agent_versions',
  'get_agent_version', 'set_production_version', 'connect_agent', 'scan_agent_source',
  'list_run_calls', 'get_run_analytics',
];
// futureagi/mcp_server/views/transport.py:MCPToolListView, the same registry and enabled-tools filter.
const INTERNAL_TOOLS = '/mcp/internal/tools/';
// frontend/src/sections/agent-playground/connected/detail/agentDetailTabs.js:agentDetailPath.
const versionsPath = (agentId: string) => `/dashboard/agents/connected/${agentId}/versions`;
// frontend/src/sections/agent-playground/connected/detail/versionLabels.js:ORIGIN_LABEL.prompt,
// shown from the version record's trigger, joined to the date by AgentVersionsTab.jsx.
const PROMPT_ORIGIN = /^Prompt edited · \d{2}-\d{2}-\d{4}/;
const UI_READY = 60_000;

// simulate/serializers/response/agent_definition.py:AgentDefinitionCreateResponseSerializer.
interface CreatedAgent { agent: { id: string; agent_name: string } }
// simulate/serializers/response/agent_version.py:AgentVersionChangeResponseSerializer.
interface VersionChange { version: { id: string; version_number: number }; created: boolean; up_to_date: boolean }
// simulate/serializers/response/agent_version.py:AgentBuildPreflightResponseSerializer.
interface BuildPreflight { ok: boolean; version_id: string | null; checks: { name: string; status: string }[] }
interface InternalTools { result: { tools: { name: string }[] } }
type VersionRow = { id: string; version_number: number };
type RuntimeRow = {
  agent_version_id: string; organization_id: string; source_kind: string; trigger: string; owner: string | null;
};

test(
  'AGENT-E2E-008: an MCP client makes a new agent version through the version engine, and it is recorded',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-008',
      area: 'agents',
      userGoal: 'A developer\'s MCP client makes a new version of an agent, and the platform records it as a checked version on the agent\'s Versions page',
      steps: [
        'open an MCP session with the org key pair and toolsets=all, and list the tools',
        'create a text agent with create_agent',
        'make a new version with change_agent_version kind manual and a new prompt',
        'ask get_build_preflight about that version',
        'send the same change again',
        'open the agent\'s Versions tab',
      ],
      backendChecks: [
        'MCP tools/list has no retired legacy tool, has the versioned agent tools, and equals GET /mcp/internal/tools/ without the unlisted tools',
        'change_agent_version answers created and not up_to_date, with a version that is not the agent\'s first',
        'PG simulate_harness_agent_version_runtime holds exactly one row for the agent: the new version, in the actor org, provider source, prompt trigger, connected owner; the first version has none',
        'get_build_preflight answers for the new version and reports its version check',
        'the same change again answers up_to_date with the same version, and PG simulate_agent_version gains no row',
        'the Versions tab lists exactly v2 then v1, and only v2 shows the Prompt edited origin',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // About ten MCP and PG calls (15s on a loaded stack) + 2 x UI_READY (120s) passes the 120s default.
    test.setTimeout(180_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `e2e-agent7-${suffix}`;
    const prompt = `e2e-agent7-prompt-${suffix}`;
    const session = await mcpSession(E2E.apiUrl, actor, { toolsets: 'all' });

    await test.step('MCP tools/list serves the versioned catalog', async () => {
      const names = (await session.listTools()).map(tool => tool.name).sort();
      expect(RETIRED_TOOLS.filter(name => names.includes(name))).toEqual([]);
      expect(VERSIONED_TOOLS.filter(name => !names.includes(name))).toEqual([]);
      const internal = await actor.api.get<InternalTools>(INTERNAL_TOOLS);
      expect(names).toEqual(internal.result.tools.map(tool => tool.name)
        .filter(name => !UNLISTED_TOOLS.includes(name)).sort());
    });

    // simulate/serializers/requests/agent_definition.py:AgentDefinitionCreateRequestSerializer.
    const created = await session.callTool<CreatedAgent>('create_agent', {
      agent_name: agentName, agent_type: 'text', commit_message: 'e2e first version',
      description: `${agentName} first prompt`,
    });
    const agentId = created.agent.id;
    expect(created.agent.agent_name).toBe(agentName);
    const firstVersions = await probe.pg<VersionRow>(
      `SELECT id, version_number FROM simulate_agent_version
        WHERE agent_definition_id = $1 AND deleted = false ORDER BY version_number`, [agentId]);
    expect(firstVersions.map(row => row.version_number)).toEqual([1]);
    const firstVersionId = firstVersions[0].id;

    // simulate/serializers/requests/agent_version.py:AgentVersionChangeRequestSerializer, kind manual.
    const change = { agent_id: agentId, kind: 'manual', prompt };
    const changed = await session.callTool<VersionChange>('change_agent_version', change);
    const versionId = changed.version.id;
    await testInfo.attach('seeded-agent', { contentType: 'application/json', body: JSON.stringify({
      agentId, agentName, firstVersionId, versionId,
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    }) });

    await test.step('change_agent_version made a new version', async () => {
      expect({ created: changed.created, up_to_date: changed.up_to_date }).toEqual({ created: true, up_to_date: false });
      expect(versionId).not.toBe(firstVersionId);
    });

    await test.step('storage: the new version has a version record and the first has none', async () => {
      const rows = await probe.pg<RuntimeRow>(
        `SELECT agent_version_id, organization_id, source_kind, trigger,
                agent_payload->>'definition_owner' AS owner
           FROM simulate_harness_agent_version_runtime
          WHERE agent_definition_id = $1 AND deleted = false`, [agentId]);
      expect(rows).toEqual([{ agent_version_id: versionId, organization_id: actor.organizationId,
        source_kind: 'provider', trigger: 'prompt', owner: 'connected' }]);
    });

    await test.step('get_build_preflight answers for the new version', async () => {
      const preflight = await session.callTool<BuildPreflight>('get_build_preflight',
        { agent_id: agentId, version_id: versionId });
      await testInfo.attach('build-preflight', { contentType: 'application/json', body: JSON.stringify(preflight) });
      expect(preflight.version_id).toBe(versionId);
      expect(preflight.checks.map(check => check.name)).toContain('version');
    });

    await test.step('the same change again is up to date', async () => {
      const again = await session.callTool<VersionChange>('change_agent_version', change);
      expect({ created: again.created, up_to_date: again.up_to_date, id: again.version.id })
        .toEqual({ created: false, up_to_date: true, id: versionId });
      const versions = await probe.pg<VersionRow>(
        `SELECT id, version_number FROM simulate_agent_version
          WHERE agent_definition_id = $1 AND deleted = false ORDER BY version_number`, [agentId]);
      expect(versions.map(row => row.id)).toEqual([firstVersionId, versionId]);
    });

    await test.step('UI: the Versions tab shows the recorded version', async () => {
      await page.goto(versionsPath(agentId), { waitUntil: 'domcontentloaded' });
      await expect(page.getByTestId('version-label')).toHaveText(['v2', 'v1'], { timeout: UI_READY });
      const entry = (label: string) => page.getByTestId('version-entry')
        .filter({ has: page.getByTestId('version-label').filter({ hasText: new RegExp(`^${label}$`) }) });
      await expect(entry('v2').getByText(PROMPT_ORIGIN)).toBeVisible({ timeout: UI_READY });
      await expect(entry('v1').getByText(/^Prompt edited/)).toHaveCount(0);
    }, { timeout: 2 * UI_READY });
  },
);
