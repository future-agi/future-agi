import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.agentDefinitions create, detail and edit.
const CREATE_AGENT = '/simulate/agent-definitions/create/';
const AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
const EDIT_AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/edit/`;
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx COMMIT_MESSAGE and payload(): the body the
// chat endpoint form posts; a WebSocket agent adds chat_transport
// (_connect_body in futureagi/simulate/tests/test_chat_endpoint_transports.py).
const FORM_COMMIT_MESSAGE = 'Connected from Agents';
const WEBSOCKET = { chat_transport: { transport: 'websocket' } };
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentConnectionsTab.tsx: the Reached at row, its Edit button
// and the editor's field.
const REACH_ROW = 'connections-reach-row';
const EDIT_BUTTON = 'connections-endpoint-edit';
const URL_LABEL = 'Endpoint URL';
// futureagi/simulate/serializers/requests/agent_definition.py _check_url_fits_transport: the schemes its refusal names.
const NEEDED_SCHEMES = 'ws:// or wss://';
const UI_READY = 60_000;

type AgentBody = { id: string; websocket_url: string | null };
// futureagi/tfc/utils/api_errors.py build_error_envelope (the part read here).
type RefusalBody = { details?: Record<string, string[]> };

test(
  'AGENT-E2E-033: a WebSocket chat agent refuses an https URL and keeps the one it had',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-033',
      area: 'agents',
      userGoal: 'A developer who gives a WebSocket chat agent an https address is told to use ws:// or wss://, and the agent keeps the URL that works',
      steps: [
        'seed a WebSocket chat agent and an HTTP chat agent through the Agents API, as the connect form does',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the WebSocket agent by its minted name and open it',
        'open Connections and press Edit on the endpoint',
        'type an https URL on the same host, press Save and read the refusal',
        'press Cancel, then reload the page',
      ],
      backendChecks: [
        'editing the WebSocket agent to an https URL answers 400 on websocket_url',
        'editing the HTTP agent to an ftp URL answers 400 on websocket_url',
        'connecting an HTTP agent on an ftp URL answers 400 on websocket_url and stores no agent',
        'editing the WebSocket agent to another wss URL answers 200, and the agent serves it',
        'Postgres holds the accepted wss URL for the WebSocket agent and the first URL for the HTTP agent',
      ],
      browserChecks: [
        'the endpoint row names ws:// or wss:// after the save',
        'the endpoint row shows the seeded wss URL after Cancel and after a reload',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Sign-in, the agent from the list, the refused save, the reload, each UI_READY, and the API and PG reads.
    test.setTimeout(5 * UI_READY);
    const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const host = `e2e-agent33-${token}.example.com`;
    const socketName = `e2e-agent33-socket-${token}`;
    const httpName = `e2e-agent33-http-${token}`;
    const refusedName = `e2e-agent33-refused-${token}`;
    const socketUrl = `wss://${host}/chat`;
    const movedSocketUrl = `wss://${host}/moved`;
    const httpUrl = `https://${host}/v1/chat/completions`;
    const connectBody = (agentName: string, websocketUrl: string) => ({
      agent_type: 'text',
      agent_name: agentName,
      provider: 'others',
      languages: ['en'],
      commit_message: FORM_COMMIT_MESSAGE,
      description: `You answer billing questions for ${agentName}.`,
      websocket_url: websocketUrl,
    });

    const { socketId, httpId } = await test.step('seed a WebSocket agent and an HTTP agent', async () => {
      const socket = await actor.api.post<{ agent: AgentBody }>(CREATE_AGENT, { ...connectBody(socketName, socketUrl), ...WEBSOCKET });
      const http = await actor.api.post<{ agent: AgentBody }>(CREATE_AGENT, connectBody(httpName, httpUrl));
      const seeded = { socketId: socket.agent.id, httpId: http.agent.id };
      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({ ...seeded, socketName, httpName, refusedName, socketUrl, httpUrl, organizationId: actor.organizationId }, null, 2),
      });
      return seeded;
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const reachRow = page.getByTestId(REACH_ROW);
    await test.step('open the WebSocket agent\'s Connections from the Agents list', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(socketName, { timeout: UI_READY });
      await page.getByRole('grid').getByText(socketName, { exact: true }).click({ timeout: UI_READY });
      await page.getByRole('tab', { name: 'Connections', exact: true }).click({ timeout: UI_READY });
      await expect(reachRow.getByText(socketUrl, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: an https URL is refused and the row keeps the wss one', async () => {
      await reachRow.getByTestId(EDIT_BUTTON).click({ timeout: UI_READY });
      await reachRow.getByLabel(URL_LABEL, { exact: true }).fill(`https://${host}/moved`, { timeout: UI_READY });
      await reachRow.getByRole('button', { name: 'Save', exact: true }).click({ timeout: UI_READY });
      await expect(reachRow).toContainText(NEEDED_SCHEMES, { timeout: UI_READY });
      await reachRow.getByRole('button', { name: 'Cancel', exact: true }).click({ timeout: UI_READY });
      await expect(reachRow.getByText(socketUrl, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: the wss URL is still there after a reload', async () => {
      await page.reload({ waitUntil: 'domcontentloaded', timeout: UI_READY });
      await expect(reachRow.getByText(socketUrl, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('api: a URL whose scheme does not fit the agent is refused', async () => {
      const refusals = {
        httpsOnWebSocket: await actor.api.request<RefusalBody>('put', EDIT_AGENT(socketId), { data: { websocket_url: `https://${host}/moved` } }),
        ftpOnHttp: await actor.api.request<RefusalBody>('put', EDIT_AGENT(httpId), { data: { websocket_url: `ftp://${host}/moved` } }),
        ftpOnConnect: await actor.api.request<RefusalBody>('post', CREATE_AGENT, { data: connectBody(refusedName, `ftp://${host}/new`) }),
      };
      await testInfo.attach('refusals', { contentType: 'application/json', body: JSON.stringify(refusals, null, 2) });
      for (const [name, refusal] of Object.entries(refusals)) {
        expect(refusal.status, name).toBe(400);
        expect(Object.keys(refusal.body.details ?? {}), name).toEqual(['websocket_url']);
      }
    });

    await test.step('api: another wss URL is accepted', async () => {
      const edited = await actor.api.request('put', EDIT_AGENT(socketId), { data: { websocket_url: movedSocketUrl } });
      expect(edited.status, JSON.stringify(edited.body)).toBe(200);
      const agent = await actor.api.get<AgentBody>(AGENT(socketId));
      expect({ id: agent.id, websocket_url: agent.websocket_url }).toEqual({ id: socketId, websocket_url: movedSocketUrl });
    });

    await test.step('storage: only the accepted URL is saved and the refused agent does not exist', async () => {
      const rows = await probe.pg<{ agent_name: string; id: string; websocket_url: string }>(
        `SELECT agent_name, id::text AS id, websocket_url
           FROM simulate_agent_definition
          WHERE organization_id = $1::uuid AND agent_name = ANY($2::text[])
          ORDER BY agent_name`,
        [actor.organizationId, [socketName, httpName, refusedName]],
      );
      await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
      expect(rows).toEqual([
        { agent_name: httpName, id: httpId, websocket_url: httpUrl },
        { agent_name: socketName, id: socketId, websocket_url: movedSocketUrl },
      ]);
    });
  },
);
