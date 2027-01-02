import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { UNLISTED_TOOLS, mcpSession } from '../../lib/mcp-client';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { seedEnvironment } from '../../lib/environment-seed';

// futureagi/mcp_server/catalog/tools.yaml: the GitHub connection and agent archive tools.
const NEW_TOOLS = [
  'archive_agent', 'list_integration_connections', 'list_source_repositories', 'list_source_branches',
];
// futureagi/mcp_server/views/transport.py:MCPToolListView, the same registry and enabled-tools filter.
const INTERNAL_TOOLS = '/mcp/internal/tools/';
// futureagi/integrations/urls.py: IntegrationConnectionViewSet list, the route list_integration_connections calls.
const CONNECTIONS = '/integrations/connections/';
// futureagi/simulate/urls.py:AgentDefinitionListView, the list the Agents page calls (frontend/src/api/agents/connectedAgents.js).
const AGENT_LIST = '/simulate/agent-definitions/';
// frontend/src/routes/paths.js: agents, the connected agents list (ConnectedAgentsView.jsx).
const AGENTS_PAGE = '/dashboard/agents/connected';
const UI_READY = 60_000;

// simulate/serializers/response/agent_definition.py:AgentDefinitionCreateResponseSerializer.
interface CreatedAgent { agent: { id: string; agent_name: string } }
// integrations/serializers/contracts.py:IntegrationConnectionListResultSerializer.
interface ConnectionPage { metadata: unknown; connections: { id: string; platform: string }[] }
interface ConnectionList { result: ConnectionPage }
// simulate/views/agent_definition.py:AgentDefinitionListView, a paginated envelope.
interface AgentPage { count: number; results: { id: string }[] }
interface InternalTools { result: { tools: { name: string }[] } }
type DeletedRow = { id: string; deleted: boolean };

test(
  'AGENT-E2E-012: an MCP client finds the GitHub connection and archives an agent, which leaves the Agents page',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-012',
      area: 'agents',
      userGoal: 'A developer\'s MCP client finds the workspace\'s GitHub connection and archives an agent it no longer needs, and the agent leaves the Agents page',
      steps: [
        'open an MCP session with the org key pair and toolsets=all, and list the tools',
        'list the workspace\'s GitHub connections with list_integration_connections',
        'ask list_source_repositories for a connection outside the workspace',
        'create a text agent with create_agent',
        'search the Agents page for it',
        'archive it with archive_agent',
        'search the Agents page for it again',
        'archive the code agent that owns a seeded environment',
      ],
      backendChecks: [
        'MCP tools/list has archive_agent, list_integration_connections, list_source_repositories and list_source_branches, and equals GET /mcp/internal/tools/ without the unlisted tools',
        'list_integration_connections with platform github answers the same connections as GET /integrations/connections/?platform=github',
        'list_source_repositories on a connection outside the workspace answers HTTP_404 with code not_found',
        'after archive_agent, PG simulate_agent_definition and every simulate_agent_version row of the agent are deleted',
        'after archive_agent, GET /simulate/agent-definitions/ with the agent\'s name lists nothing',
        'the Agents page lists the agent before archive_agent and not after',
        'archive_agent on an agent that owns an environment answers HTTP_409 with code agent_in_use, and its PG row stays not deleted',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Environment seed (~15s) + a span settling (SPAN_VISIBLE, 15s) + about 15 MCP, REST and PG calls
    // (15s on a loaded stack) + 2 x UI_READY (120s) passes the 120s default.
    test.setTimeout(180_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `e2e-agent11-${suffix}`;
    const projectName = `e2e-agent11-project-${suffix}`;
    const session = await mcpSession(E2E.apiUrl, actor, { toolsets: 'all' });

    await test.step('MCP tools/list serves the new tools', async () => {
      const names = (await session.listTools()).map(tool => tool.name).sort();
      expect(NEW_TOOLS.filter(name => !names.includes(name))).toEqual([]);
      const internal = await actor.api.get<InternalTools>(INTERNAL_TOOLS);
      expect(names).toEqual(internal.result.tools.map(tool => tool.name)
        .filter(name => !UNLISTED_TOOLS.includes(name)).sort());
    });

    await test.step('list_integration_connections answers the REST list', async () => {
      const viaMcp = await session.callTool<ConnectionPage>('list_integration_connections', { platform: 'github' });
      const viaRest = await actor.api.get<ConnectionList>(CONNECTIONS, { platform: 'github' });
      expect(viaMcp).toEqual(viaRest.result);
    });

    await test.step('list_source_repositories refuses a connection outside the workspace', async () => {
      const refused = await session.callToolError('list_source_repositories', { connection_id: randomUUID() });
      expect({ code: refused.code, server: (refused.details as { code?: string })?.code })
        .toEqual({ code: 'HTTP_404', server: 'not_found' });
    });

    // simulate/serializers/requests/agent_definition.py:AgentDefinitionCreateRequestSerializer.
    const created = await session.callTool<CreatedAgent>('create_agent', {
      agent_name: agentName, agent_type: 'text', commit_message: 'e2e first version',
      description: `${agentName} first prompt`,
    });
    const agentId = created.agent.id;
    await testInfo.attach('seeded-agent', { contentType: 'application/json', body: JSON.stringify({
      agentId, agentName, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    }) });
    expect(created.agent.agent_name).toBe(agentName);

    const agentRow = page.getByTestId(`modality-icon-${agentId}`);
    const searchAgents = async () => {
      await page.goto(AGENTS_PAGE, { waitUntil: 'domcontentloaded' });
      await page.getByPlaceholder('Search').fill(agentName);
    };

    await test.step('UI: the Agents page lists the new agent', async () => {
      await searchAgents();
      await expect(agentRow).toHaveCount(1, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await session.callTool('archive_agent', { agent_id: agentId });

    await test.step('storage: the agent and its versions are deleted', async () => {
      const agents = await probe.pg<DeletedRow>(
        'SELECT id, deleted FROM simulate_agent_definition WHERE id = $1 AND organization_id = $2',
        [agentId, actor.organizationId]);
      expect(agents).toEqual([{ id: agentId, deleted: true }]);
      const versions = await probe.pg<DeletedRow>(
        'SELECT id, deleted FROM simulate_agent_version WHERE agent_definition_id = $1', [agentId]);
      expect(versions.length).toBeGreaterThan(0);
      expect(versions.filter(row => !row.deleted)).toEqual([]);
    });

    await test.step('API: the agent list no longer has it', async () => {
      const listed = await actor.api.get<AgentPage>(AGENT_LIST, { search: agentName });
      expect(listed.results.map(row => row.id)).toEqual([]);
    });

    await test.step('UI: the Agents page no longer lists it', async () => {
      await page.goto(AGENTS_PAGE, { waitUntil: 'domcontentloaded' });
      const noAgents = page.getByText('No agents yet');
      await expect(noAgents.or(page.getByTestId(/^modality-icon-/)).first()).toBeVisible({ timeout: UI_READY });
      if (!(await noAgents.isVisible())) {
        await page.getByPlaceholder('Search').fill(agentName);
        await expect(page.getByText('No agents match your search or filters').first())
          .toBeVisible({ timeout: UI_READY });
      }
      await expect(agentRow).toHaveCount(0);
    }, { timeout: UI_READY });

    await test.step('archive_agent refuses an agent an environment still tests', async () => {
      await sendTrace(page.request, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
        traceId: randomUUID(), resourceAttributes: { project_type: 'observe' },
        rootName: `e2e-agent11-turn-${suffix}`, childName: 'llm_call',
      });
      let projectId = '';
      await expect.poll(async () => {
        const projects = await probe.pg<{ id: string }>(
          'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
          [projectName, actor.organizationId, actor.workspaceId]);
        projectId = projects[0]?.id ?? '';
        return projects.length;
      }, POLL.SPAN_VISIBLE).toBe(1);
      const environment = seedEnvironment({
        organizationId: actor.organizationId, workspaceId: actor.workspaceId,
        name: `e2e-agent11-env-${suffix}`, owner: { projectId },
      });
      const ownerId = environment.owner?.agentDefinitionId ?? '';
      await testInfo.attach('seeded-environment', { contentType: 'application/json', body: JSON.stringify({
        projectId, environmentId: environment.environmentId, ownerId,
      }) });
      expect(ownerId).not.toBe('');

      const refused = await session.callToolError('archive_agent', { agent_id: ownerId });
      expect({ code: refused.code, server: (refused.details as { code?: string })?.code })
        .toEqual({ code: 'HTTP_409', server: 'agent_in_use' });
      const owner = await probe.pg<DeletedRow>(
        'SELECT id, deleted FROM simulate_agent_definition WHERE id = $1', [ownerId]);
      expect(owner).toEqual([{ id: ownerId, deleted: false }]);
    });
  },
);
