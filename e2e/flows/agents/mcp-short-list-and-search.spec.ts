import { test, expect } from '../../lib/fixtures';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { mcpSession } from '../../lib/mcp-client';

// futureagi/mcp_server/surface.py: the three tools that find and run every tool the default list leaves out.
const REACH_THE_REST = ['run_read_tool', 'run_write_tool', 'search_tools'];
// futureagi/mcp_server/catalog/surface.yaml, core: a few of the tools the plain URL lists.
const COMMON_TOOLS = ['list_projects', 'run_sql', 'search_traces', 'whoami'];
// The default list stays short: 28 common tools and the three above.
const DEFAULT_LIST_LIMIT = 40;
// frontend/src/routes/paths.js: agents, the connected agents list (ConnectedAgentsView.jsx).
const AGENTS_PAGE = '/dashboard/agents/connected';
const UI_READY = 60_000;

// futureagi/mcp_server/tool_search.py:search_tools.
interface FoundTools {
  tools: { name: string; access: string; run_with: string; input_schema: { properties?: Record<string, unknown> } }[];
}
// simulate/serializers/response/agent_definition.py:AgentDefinitionCreateResponseSerializer.
interface CreatedAgent { agent: { id: string; agent_name: string } }
type DeletedRow = { id: string; deleted: boolean };

test(
  'AGENT-E2E-060: a coding agent on the plain MCP URL finds an unlisted tool by search and runs it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-060',
      area: 'agents',
      userGoal: 'A developer connects a coding agent to the plain MCP URL, and it finds and runs a tool that is not in its short list',
      steps: [
        'open an MCP session on the plain URL and list the tools',
        'search for a way to archive an agent with search_tools',
        'create a text agent through run_write_tool',
        'search the Agents page for it',
        'try to archive it with run_read_tool',
        'try to archive it on a connection with read_only=true',
        'archive it through run_write_tool',
      ],
      backendChecks: [
        'MCP tools/list has the common tools, search_tools, run_read_tool and run_write_tool, at most 40 tools, and not archive_agent',
        'search_tools answers archive_agent with its input schema, access and run_write_tool as its runner',
        'run_read_tool on archive_agent answers WRONG_RUNNER and names run_write_tool, and the PG row stays not deleted',
        'a read_only=true connection has no run_write_tool, answers READ_ONLY, and the PG row stays not deleted',
        'after archive_agent through run_write_tool, PG simulate_agent_definition of the agent is deleted',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // About ten MCP and PG calls (15s on a loaded stack) + UI_READY (60s) stays inside the 120s default.
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `e2e-agent60-${suffix}`;
    const session = await mcpSession(E2E.apiUrl, actor);

    await test.step('MCP tools/list is short and can reach the rest', async () => {
      const names = (await session.listTools()).map(tool => tool.name);
      expect([...REACH_THE_REST, ...COMMON_TOOLS].filter(name => !names.includes(name))).toEqual([]);
      expect(names.length).toBeLessThanOrEqual(DEFAULT_LIST_LIMIT);
      expect(names).not.toContain('archive_agent');
    });

    await test.step('search_tools finds archive_agent and says how to run it', async () => {
      const found = await session.callTool<FoundTools>('search_tools', { query: 'archive an agent I no longer need' });
      const archive = found.tools.find(tool => tool.name === 'archive_agent');
      expect(archive?.run_with).toBe('run_write_tool');
      expect(archive?.access).not.toBe('read');
      expect(Object.keys(archive?.input_schema.properties ?? {})).toContain('agent_id');
    });

    const created = await session.callTool<CreatedAgent>('run_write_tool', {
      name: 'create_agent',
      arguments: {
        agent_name: agentName, agent_type: 'text', commit_message: 'e2e first version',
        description: `${agentName} first prompt`,
      },
    });
    const agentId = created.agent.id;
    await testInfo.attach('seeded-agent', { contentType: 'application/json', body: JSON.stringify({
      agentId, agentName, organizationId: actor.organizationId, workspaceId: actor.workspaceId,
    }) });
    const agentRows = () => probe.pg<DeletedRow>(
      'SELECT id, deleted FROM simulate_agent_definition WHERE id = $1 AND organization_id = $2',
      [agentId, actor.organizationId]);

    await test.step('UI: the Agents page lists the new agent', async () => {
      await page.goto(AGENTS_PAGE, { waitUntil: 'domcontentloaded' });
      await page.getByPlaceholder('Search').fill(agentName);
      await expect(page.getByTestId(`modality-icon-${agentId}`)).toHaveCount(1, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('run_read_tool refuses a tool that changes data', async () => {
      const refused = await session.callToolError('run_read_tool', {
        name: 'archive_agent', arguments: { agent_id: agentId },
      });
      expect(refused.code).toBe('WRONG_RUNNER');
      expect(refused.message).toContain('run_write_tool');
      expect(await agentRows()).toEqual([{ id: agentId, deleted: false }]);
    });

    await test.step('a read-only connection refuses it too', async () => {
      const readOnly = await mcpSession(E2E.apiUrl, actor, { readOnly: true });
      const names = (await readOnly.listTools()).map(tool => tool.name);
      expect(names).toContain('run_read_tool');
      expect(names).not.toContain('run_write_tool');
      const refused = await readOnly.callToolError('archive_agent', { agent_id: agentId });
      expect(refused.code).toBe('READ_ONLY');
      expect(await agentRows()).toEqual([{ id: agentId, deleted: false }]);
    });

    await test.step('run_write_tool archives the agent', async () => {
      await session.callTool('run_write_tool', { name: 'archive_agent', arguments: { agent_id: agentId } });
      expect(await agentRows()).toEqual([{ id: agentId, deleted: true }]);
    });
  },
);
