import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// When agent reading is off (Standalone leaves HARNESS_AGENT_READING_ENABLED unset),
// useConnectAgentPath() routes Agents › New agent › Connect agents to Build environment
// (?tab=build) instead of /dashboard/agents/connect, the page this flow drives.
test.skip(
  process.env.E2E_STACK === 'standalone',
  'Agents › Connect routes to /dashboard/agents/connect only when agent reading is enabled on the distributed stack',
);

// frontend/src/utils/axios.js agentDefinitions.create, posted by PlatformConnectFlow.jsx.
const CREATE_PATH = '/simulate/agent-definitions/create/';
// frontend/src/sections/simulate/environments/buildDrawer/buildDrawerCatalog.js TABS and the
// chat_endpoint, cua_endpoint and url_to_gym rows; ConnectSection.jsx WayRow names each row
// button "Connect <name>".
const OTHER_WAYS_TAB = /^Other ways\b/;
const CHAT_ENDPOINT_ROW = 'Connect Chat endpoint';
const CUA_ENDPOINT_ROW = 'Connect Remote CUA endpoint';
const URL_TO_GYM_ROW = 'Connect Website URL (URL-to-Gym)';
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx: the chat_endpoint
// field aria-labels and its submit button.
const NAME_LABEL = 'Agent name';
const ENDPOINT_URL_LABEL = 'Endpoint URL';
const MODEL_LABEL = 'Model name (optional)';
const KEY_LABEL = 'API key (optional)';
const PROMPT_LABEL = 'System prompt';
const CONNECT_BUTTON = 'Connect agent';
// futureagi/simulate/views/agent_definition.py _connected_kind and connected_payload in
// futureagi/simulate/services/agent_versions.py: a chat endpoint is saved as connector http in
// connect_only mode, and connect makes no call to the endpoint, so a made-up URL connects.
const CONNECTOR = 'http';
const MODE = 'connect_only';
const UI_READY = 60_000;

// futureagi/simulate/views/agent_definition.py CreateAgentDefinitionView: the 201 body.
interface CreatedAgent {
  agent: { id: string };
}

interface RuntimeRow {
  connector: string | null;
  mode: string | null;
  url: string | null;
  model: string | null;
  prompt: string | null;
  payload: string;
}

test(
  'AGENT-E2E-024: connecting a chat endpoint from the Agents page saves the agent with a version a build can use',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-024',
      area: 'agents',
      userGoal:
        'A developer connects an OpenAI-compatible chat endpoint from the Agents page, and the agent is saved with a first version a build can use',
      steps: [
        'sign in through /auth/jwt/login',
        'open Agents from the sidebar and click New agent › Connect agents',
        'open the Other ways tab and see the Chat endpoint row, without the Remote CUA endpoint and Website URL (URL-to-Gym) rows',
        'click Chat endpoint and see its drawer open on source=chat_endpoint with the Endpoint URL field',
        'fill the agent name, endpoint URL, model, API key and system prompt, and press Connect agent',
        'land on the new agent',
      ],
      backendChecks: [
        'the create request answers 201',
        "exactly one PG simulate_harness_agent_version_runtime row for the agent's versions, with connector http, mode connect_only, and the typed URL, model and system prompt in its config",
        "the API key typed is nowhere in that row's agent_payload",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(6 * UI_READY);
    const minted = `e2e-agent23-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = minted;
    const endpointUrl = `https://e2e-chat-endpoint.example.com/${minted}/v1/chat/completions`;
    const model = `${minted}-model`;
    const apiKey = `sk-e2e-not-real-${minted}`;
    const prompt = `You answer billing questions for ${minted}.`;
    await testInfo.attach('minted', { contentType: 'application/json',
      body: JSON.stringify({ agentName, endpointUrl, model, prompt, organizationId: actor.organizationId }) });

    await test.step('sign in through the login page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open Agents › New agent › Connect agents', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected$/, { timeout: UI_READY });
      await page.getByRole('button', { name: 'New agent', exact: true }).click();
      await page.getByRole('menuitem', { name: /Connect agents/i }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect$/, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const chatRow = page.getByRole('button', { name: CHAT_ENDPOINT_ROW, exact: true });
    await test.step('the Other ways tab lists Chat endpoint and not the build-only ways', async () => {
      await page.getByRole('tab', { name: OTHER_WAYS_TAB }).click();
      await expect(chatRow).toBeEnabled({ timeout: UI_READY });
      await expect(page.getByRole('button', { name: CUA_ENDPOINT_ROW, exact: true })).toHaveCount(0);
      await expect(page.getByRole('button', { name: URL_TO_GYM_ROW, exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });

    await test.step('Chat endpoint opens its drawer', async () => {
      await chatRow.click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect\?source=chat_endpoint$/, { timeout: UI_READY });
      await expect(page.getByRole('textbox', { name: ENDPOINT_URL_LABEL, exact: true }))
        .toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const connect = page.getByRole('button', { name: CONNECT_BUTTON, exact: true });
    await test.step('fill the endpoint form', async () => {
      await page.getByLabel(NAME_LABEL, { exact: true }).fill(agentName);
      await page.getByLabel(ENDPOINT_URL_LABEL, { exact: true }).fill(endpointUrl);
      await page.getByLabel(MODEL_LABEL, { exact: true }).fill(model);
      await page.getByLabel(KEY_LABEL, { exact: true }).fill(apiKey);
      await page.getByLabel(PROMPT_LABEL, { exact: true }).fill(prompt);
      await expect(connect).toBeEnabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    let agentId = '';
    await test.step('connect saves the agent and opens it', async () => {
      const created = page.waitForResponse(
        (r) => r.url().endsWith(CREATE_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await connect.click();
      const response = await created;
      const body = await response.text();
      await testInfo.attach('create-response', { contentType: 'application/json', body });
      expect(response.status(), body).toBe(201);
      agentId = (JSON.parse(body) as CreatedAgent).agent.id;
      await testInfo.attach('agent', { contentType: 'application/json', body: JSON.stringify({ agentId }) });
      await expect(page).toHaveURL(new RegExp(`/dashboard/agents/connected/${agentId}/overview$`), { timeout: UI_READY });
      await expect(page.getByText(agentName, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('the first version is an http connect-only runtime with the typed endpoint', async () => {
      const runtimes = await probe.pg<RuntimeRow>(
        `SELECT r.agent_payload->>'connector' AS connector,
                r.agent_payload->>'mode' AS mode,
                r.agent_payload->'config'->>'url' AS url,
                r.agent_payload->'config'->>'model' AS model,
                r.agent_payload->'config'->>'target_system_prompt' AS prompt,
                r.agent_payload::text AS payload
           FROM simulate_harness_agent_version_runtime r
           JOIN simulate_agent_version v ON v.id = r.agent_version_id
          WHERE v.agent_definition_id = $1`,
        [agentId]);
      await testInfo.attach('runtimes', { contentType: 'application/json', body: JSON.stringify(runtimes) });
      const saved = runtimes.map((r) => ({
        connector: r.connector, mode: r.mode, url: r.url, model: r.model, prompt: r.prompt,
      }));
      expect(saved).toEqual([
        { connector: CONNECTOR, mode: MODE, url: endpointUrl, model, prompt },
      ]);
      expect(runtimes[0].payload).not.toContain(apiKey);
    });
  },
);
