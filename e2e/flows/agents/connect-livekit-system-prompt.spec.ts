import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/sections/agent-playground/connect/connectSources.js PLATFORM_SOURCES: the LiveKit drawer.
const CONNECT_LIVEKIT = '/dashboard/agents/connect?source=livekit';
// frontend/src/utils/axios.js agentDefinitions.create, posted by PlatformConnectFlow.jsx.
const CREATE_PATH = '/simulate/agent-definitions/create/';
// PlatformConnectFlow.jsx (PLATFORMS.livekit idLabel, the aria-labels) and
// frontend/src/sections/simulate/environments/hostedPlatforms.js (livekit keyLabel).
const NAME_LABEL = 'Agent name';
const AGENT_NAME_LABEL = 'LiveKit agent name';
const URL_LABEL = 'LiveKit URL';
const KEY_LABEL = 'LiveKit API key';
const SECRET_LABEL = 'LiveKit API secret';
const PROMPT_LABEL = 'System prompt';
// hostedPlatforms.js livekit idHelper and keyPlaceholder.
const AGENT_NAME_HINT = 'Enter it exactly as it appears in your LiveKit dashboard, including case.';
const KEY_PLACEHOLDER = 'APIxxxxxxxxxxxx';
// LiveKit is saved without any provider read (futureagi/simulate/services/provider_profile.py
// reads_at_connect is Vapi and Retell only), so made-up values connect.
const LIVEKIT_URL = 'wss://e2e-not-real.livekit.cloud';
const FAKE_KEY = 'APIe2enotreal';
const FAKE_SECRET = 'e2e-livekit-secret-not-real';
const UI_READY = 60_000;

// futureagi/simulate/views/agent_definition.py CreateAgentDefinitionView: the 201 body.
interface CreatedAgent {
  agent: { id: string };
}

test(
  'AGENT-E2E-010: connecting a LiveKit agent asks for its system prompt and saves the agent with it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-010',
      area: 'agents',
      userGoal: 'A developer connects a LiveKit agent, gives its system prompt, and the agent is saved with that prompt',
      steps: [
        'open Agents › New agent › LiveKit',
        'see the hint to enter the LiveKit agent name exactly as the LiveKit dashboard shows it, and the LiveKit key placeholder',
        'fill the name, LiveKit agent name, URL, key and secret, and see Connect agent stay off',
        'type the system prompt and see Connect agent turn on',
        'press Connect agent and land on the new agent',
      ],
      backendChecks: [
        'the create request carries the prompt as system_prompt and no description, and answers 201',
        'the PG simulate_agent_definition row has the prompt as its description',
        "the PG runtime of the agent's version has the prompt as agent_payload.config.target_system_prompt",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    const minted = `e2e-agent10-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = minted;
    const livekitAgentName = `${minted}-lk`;
    const prompt = `You answer returns for ${minted}.`;
    await testInfo.attach('minted', { contentType: 'application/json',
      body: JSON.stringify({ agentName, livekitAgentName, prompt, organizationId: actor.organizationId }) });

    await test.step('the LiveKit form shows the agent name hint and the key placeholder', async () => {
      await page.goto(CONNECT_LIVEKIT, { waitUntil: 'domcontentloaded' });
      await expect(page.getByText(AGENT_NAME_HINT, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByLabel(KEY_LABEL, { exact: true }))
        .toHaveAttribute('placeholder', KEY_PLACEHOLDER, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const connect = page.getByRole('button', { name: 'Connect agent' });
    await test.step('connect stays off until the system prompt is given', async () => {
      await page.getByLabel(NAME_LABEL, { exact: true }).fill(agentName);
      await page.getByLabel(AGENT_NAME_LABEL, { exact: true }).fill(livekitAgentName);
      await page.getByLabel(URL_LABEL, { exact: true }).fill(LIVEKIT_URL);
      await page.getByLabel(KEY_LABEL, { exact: true }).fill(FAKE_KEY);
      await page.getByLabel(SECRET_LABEL, { exact: true }).fill(FAKE_SECRET);
      await expect(connect).toBeDisabled({ timeout: UI_READY });
      await page.getByLabel(PROMPT_LABEL, { exact: true }).fill(prompt);
      await expect(connect).toBeEnabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    let agentId = '';
    await test.step('connect sends the prompt as system_prompt and opens the agent', async () => {
      const created = page.waitForResponse(
        (r) => r.url().endsWith(CREATE_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await connect.click();
      const response = await created;
      const sent = response.request().postDataJSON() as Record<string, unknown>;
      const body = await response.text();
      await testInfo.attach('create-response', { contentType: 'application/json', body });
      expect(response.status(), body).toBe(201);
      expect(sent.system_prompt).toBe(prompt);
      expect(sent).not.toHaveProperty('description');
      agentId = (JSON.parse(body) as CreatedAgent).agent.id;
      await testInfo.attach('agent', { contentType: 'application/json', body: JSON.stringify({ agentId }) });
      await expect(page).toHaveURL(new RegExp(`/${agentId}/overview$`), { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('the agent is saved with the prompt', async () => {
      const agents = await probe.pg<{ id: string; description: string }>(
        `SELECT id::text AS id, description FROM simulate_agent_definition
          WHERE organization_id = $1 AND agent_name = $2`,
        [actor.organizationId, agentName]);
      expect(agents).toEqual([{ id: agentId, description: prompt }]);

      const runtimes = await probe.pg<{ prompt: string | null }>(
        `SELECT r.agent_payload->'config'->>'target_system_prompt' AS prompt
           FROM simulate_harness_agent_version_runtime r
           JOIN simulate_agent_version v ON v.id = r.agent_version_id
          WHERE v.agent_definition_id = $1`,
        [agentId]);
      expect(runtimes).toEqual([{ prompt }]);
    });
  },
);
