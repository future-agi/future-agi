import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.agentDefinitions create and list. The Agents table reads the list with a GET
// whose query holds `search` and one `source` per ticked value (frontend/src/api/agents/connectedAgents.js
// buildConnectedAgentsParams, frontend/src/utils/utils.js paramsSerializer).
const CREATE_AGENT = '/simulate/agent-definitions/create/';
const AGENT_LIST = '/simulate/agent-definitions/';
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx COMMIT_MESSAGE and payload(): the bodies the
// chat endpoint and phone forms post.
const FORM_COMMIT_MESSAGE = 'Connected from Agents';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// futureagi/simulate/constants/agent_filters.py AGENT_SOURCE_VALUES and
// frontend/src/sections/common/agents/connectedAgentLabels.js SOURCE_LABELS.
const CHAT_SOURCE = 'chat_endpoint';
const CHAT_LABEL = 'Chat endpoint';
const PHONE_SOURCE = 'phone';
const PHONE_LABEL = 'Phone';
// frontend/src/components/filter/FilterTrigger.jsx and frontend/src/sections/projects/LLMTracing/TraceFilterPanel.jsx:
// the trigger, the empty row's property button, and the Source field, its value picker and its Chat endpoint value.
const FILTER_BUTTON = 'Filter';
const PROPERTY_BUTTON = 'Property';
const SOURCE_PROPERTY = '[data-filter-property-option="source"]';
const SOURCE_VALUES = '[data-filter-value-trigger="source"]';
const CHAT_VALUE = `[data-filter-value-option="${CHAT_SOURCE}"]`;
const VALUE_SEARCH_PLACEHOLDER = 'Search values...';
// frontend/src/sections/agent-playground/connected/detail/AgentDetailHeader.jsx SourceBadge and AgentDefinitionTab.jsx
// provenance.
const SOURCE_BADGE = 'agent-source-badge';
const ENTERED_BY_YOU = 'Read-only · entered by you';
const UI_READY = 60_000;

type AgentList = { count: number; results: { id: string; agent_name: string; source: string | null }[] };
type AgentRow = { id: string; agent_type: string; provider: string };

test(
  'AGENT-E2E-034: a chat endpoint agent is labelled Chat endpoint and the Source filter lists only it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-034',
      area: 'agents',
      userGoal: 'A developer sees which agents are chat endpoints in the Agents list, and filters the list down to them',
      steps: [
        'seed a chat endpoint agent and a phone agent through the Agents API, as the connect form does',
        'sign in through the sign-in page',
        'open Agents from the sidebar and search the token both names share',
        'read the Source of both agents',
        'open Filter, pick Source, tick Chat endpoint and close the filter',
        'open the agent that is left and read its source beside its name',
        'open Definition and read where the definition comes from',
      ],
      backendChecks: [
        'both agents are stored in the actor org with provider others',
        'the filtered list request the page sends answers 200 with only the chat endpoint agent, its source chat_endpoint',
        'the list endpoint returns only the chat endpoint agent for source chat_endpoint and only the phone agent for source phone',
      ],
      browserChecks: [
        'the Source column reads Chat endpoint and Phone',
        'the filtered list shows only the chat endpoint agent',
        'the agent\'s badge reads Chat endpoint and its definition is entered by you',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Sign-in, the list, the filter, the agent and its Definition tab, each UI_READY, and the API and PG reads.
    test.setTimeout(6 * UI_READY);
    const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const chatName = `e2e-agent34-chat-${token}`;
    const phoneName = `e2e-agent34-phone-${token}`;
    const seededBody = (agentName: string) => ({
      agent_name: agentName,
      provider: 'others',
      languages: ['en'],
      commit_message: FORM_COMMIT_MESSAGE,
    });

    const { chatId, phoneId } = await test.step('seed a chat endpoint agent and a phone agent', async () => {
      const chat = await actor.api.post<{ agent: { id: string } }>(CREATE_AGENT, {
        ...seededBody(chatName),
        agent_type: 'text',
        description: `You answer billing questions for ${chatName}.`,
        websocket_url: `https://e2e-agent34-${token}.example.com/v1/chat/completions`,
      });
      const phone = await actor.api.post<{ agent: { id: string } }>(CREATE_AGENT, {
        ...seededBody(phoneName),
        agent_type: 'voice',
        inbound: true,
        target_speaks_first: false,
        contact_number: `+1415555${String(Date.now()).slice(-4)}`,
        system_prompt: `You answer the clinic line for ${phoneName}.`,
      });
      const seeded = { chatId: chat.agent.id, phoneId: phone.agent.id };
      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({ ...seeded, chatName, phoneName, organizationId: actor.organizationId }, null, 2),
      });
      return seeded;
    });

    await test.step('storage: both agents hold the same provider, so the label is worked out', async () => {
      const rows = await probe.pg<AgentRow>(
        `SELECT id::text AS id, agent_type, provider
           FROM simulate_agent_definition
          WHERE organization_id = $1::uuid AND id = ANY($2::uuid[])
          ORDER BY agent_type`,
        [actor.organizationId, [chatId, phoneId]],
      );
      await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify(rows, null, 2) });
      expect(rows).toEqual([
        { id: chatId, agent_type: 'text', provider: 'others' },
        { id: phoneId, agent_type: 'voice', provider: 'others' },
      ]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const grid = page.getByRole('grid');
    const names = grid.locator('[data-id] [data-field="name"]');
    const sourceOf = (agentId: string) => grid.locator(`[data-id="${agentId}"] [data-field="source"]`);
    await test.step('ui: the list names both sources', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(token, { timeout: UI_READY });
      await expect(names).toHaveCount(2, { timeout: UI_READY });
      await expect(sourceOf(chatId)).toHaveText(CHAT_LABEL, { timeout: UI_READY });
      await expect(sourceOf(phoneId)).toHaveText(PHONE_LABEL, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: filtering by Chat endpoint leaves only that agent', async () => {
      const filtered = page.waitForResponse((response) => {
        const url = new URL(response.url());
        return response.request().method() === 'GET' && url.pathname === AGENT_LIST
          && url.searchParams.get('search') === token
          && url.searchParams.getAll('source').join() === CHAT_SOURCE;
      }, { timeout: UI_READY });
      await page.getByRole('button', { name: FILTER_BUTTON, exact: true }).click({ timeout: UI_READY });
      await page.getByRole('button', { name: PROPERTY_BUTTON, exact: true }).click({ timeout: UI_READY });
      await page.locator(SOURCE_PROPERTY).click({ timeout: UI_READY });
      await page.locator(SOURCE_VALUES).click({ timeout: UI_READY });
      await page.locator(CHAT_VALUE).click({ timeout: UI_READY });
      const response = await filtered;
      const raw = await response.text();
      await testInfo.attach('filtered-list', { contentType: 'application/json', body: raw });
      expect(response.status(), raw).toBe(200);
      const list = JSON.parse(raw) as AgentList;
      expect(list.results.map(({ id, source }) => ({ id, source }))).toEqual([{ id: chatId, source: CHAT_SOURCE }]);
      await page.keyboard.press('Escape');
      await expect(page.getByPlaceholder(VALUE_SEARCH_PLACEHOLDER)).toBeHidden({ timeout: UI_READY });
      await page.keyboard.press('Escape');
      await expect(page.locator(SOURCE_VALUES)).toHaveCount(0, { timeout: UI_READY });
      await expect(names).toHaveText([chatName], { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: the agent carries the same label', async () => {
      await grid.getByText(chatName, { exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL((url) => url.pathname.endsWith(`/agents/connected/${chatId}/overview`), { timeout: UI_READY });
      await expect(page.getByTestId(SOURCE_BADGE)).toHaveText(CHAT_LABEL, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: the definition is entered by the person, not read from a provider', async () => {
      await page.getByRole('tab', { name: 'Definition', exact: true }).click({ timeout: UI_READY });
      await expect(page.getByText(ENTERED_BY_YOU, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('api: each source lists only its own agent', async () => {
      for (const [source, agentId] of [[CHAT_SOURCE, chatId], [PHONE_SOURCE, phoneId]]) {
        const list = await actor.api.get<AgentList>(AGENT_LIST, { search: token, source, limit: 25 });
        await testInfo.attach(`source-${source}`, { contentType: 'application/json', body: JSON.stringify(list, null, 2) });
        expect(list.results.map((agent) => ({ id: agent.id, source: agent.source })), source).toEqual([{ id: agentId, source }]);
      }
    });
  },
);
