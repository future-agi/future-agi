import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/sections/agent-playground/connect/connectSources.js PLATFORM_SOURCES: the Vapi drawer.
const CONNECT_VAPI = '/dashboard/agents/connect?source=vapi';
// frontend/src/utils/axios.js agentDefinitions.create, posted by PlatformConnectFlow.jsx.
const CREATE_PATH = '/simulate/agent-definitions/create/';
// frontend/src/sections/simulate/environments/hostedPlatforms.js (vapi idLabel, keyLabel) and
// PlatformConnectFlow.jsx (the name field's aria-label).
const NAME_LABEL = 'Agent name';
const ID_LABEL = 'Assistant ID';
const KEY_LABEL = 'Vapi API key';
// An assistant id Vapi does not know. e2e/stack/backend/settings_e2e.py points the backend's Vapi
// reads at mock-llm, which answers 404 to every route it does not serve, as Vapi does here.
const UNKNOWN_ASSISTANT = '00000000-0000-0000-0000-000000000000';
const FAKE_KEY = 'e2e-vapi-key-not-real';
// A phone agent is saved without any provider read (provider_profile.py reads_at_connect), so it
// gives the no-row check a row it must find in the same table and organization.
const CONTROL_NUMBER = '+14155551234';
const CONTROL_PROMPT = 'You answer the clinic line.';
// PlatformConnectFlow.jsx COMMIT_MESSAGE and payload(): the body the phone form posts.
const FORM_COMMIT_MESSAGE = 'Connected from Agents';
// futureagi/simulate/services/provider_profile.py connect_document: the refusal and its code.
const REFUSAL = 'Vapi has no assistant with this ID; check the ID and try again';
const REFUSAL_CODE = 'provider_agent_not_found';
const UI_READY = 60_000;

// futureagi/tfc/utils/api_errors.py build_error_envelope (the parts read here).
interface RefusalBody {
  code: string;
  error: string;
}

// futureagi/simulate/views/agent_definition.py CreateAgentDefinitionView: the 201 body.
interface CreatedAgent {
  agent: { id: string };
}

test(
  'AGENT-E2E-007: connecting a Vapi agent with an assistant id Vapi does not know is refused, says why, and saves nothing',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-007',
      area: 'agents',
      userGoal: 'A developer connects a Vapi agent with an assistant id Vapi does not know, is told so, and no agent is saved',
      steps: [
        'open Agents › New agent › Vapi',
        'name the agent, enter an assistant id Vapi does not know and an API key',
        'press Connect agent',
        'see the refusal once, on the Assistant ID field, and stay on the Vapi form',
        'save a phone-number agent through the create API, with the body the phone form posts, as the control row',
      ],
      backendChecks: [
        'the create response the page received is 422 with code provider_agent_not_found',
        'no PG simulate_agent_definition row has the minted name in the actor org, while the same query finds the control agent seeded there',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    const agentName = `e2e-agent7-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    await testInfo.attach('minted', { contentType: 'application/json',
      body: JSON.stringify({ agentName, assistantId: UNKNOWN_ASSISTANT, organizationId: actor.organizationId }) });

    await test.step('fill the Vapi form', async () => {
      await page.goto(CONNECT_VAPI, { waitUntil: 'domcontentloaded' });
      await page.getByLabel(NAME_LABEL, { exact: true }).fill(agentName);
      await page.getByLabel(ID_LABEL, { exact: true }).fill(UNKNOWN_ASSISTANT);
      await page.getByLabel(KEY_LABEL, { exact: true }).fill(FAKE_KEY);
    }, { timeout: UI_READY });

    let refusal: RefusalBody | undefined;
    await test.step('connect is refused', async () => {
      const created = page.waitForResponse(
        (r) => r.url().endsWith(CREATE_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      const connect = page.getByRole('button', { name: 'Connect agent' });
      await expect(connect).toBeEnabled({ timeout: UI_READY });
      await connect.click();
      const response = await created;
      const body = await response.text();
      await testInfo.attach('create-response', { contentType: 'application/json', body });
      expect(response.status(), body).toBe(422);
      refusal = JSON.parse(body);
    }, { timeout: UI_READY });

    await test.step('the refusal shows once, on the Assistant ID field', async () => {
      const idField = page.getByLabel(ID_LABEL, { exact: true });
      await expect(idField).toHaveAttribute('aria-invalid', 'true', { timeout: UI_READY });
      await expect(idField).toHaveAccessibleDescription(REFUSAL, { timeout: UI_READY });
      const shown = page.getByText(REFUSAL, { exact: true });
      await expect(shown.first()).toBeVisible({ timeout: UI_READY });
      expect(await shown.count()).toBe(1);
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect\?source=vapi$/, { timeout: UI_READY });
      await expect(page.getByLabel(NAME_LABEL, { exact: true })).toHaveValue(agentName, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('the refusal names the unknown assistant', async () => {
      expect(refusal?.code).toBe(REFUSAL_CODE);
      expect(refusal?.error).toBe(REFUSAL);
    });

    await test.step('no agent definition was saved', async () => {
      const controlName = `${agentName}-control`;
      const control = await actor.api.post<CreatedAgent>(CREATE_PATH, {
        agent_type: 'voice',
        agent_name: controlName,
        provider: 'others',
        languages: ['en'],
        commit_message: FORM_COMMIT_MESSAGE,
        inbound: true,
        target_speaks_first: false,
        contact_number: CONTROL_NUMBER,
        system_prompt: CONTROL_PROMPT,
      });
      await testInfo.attach('control', { contentType: 'application/json',
        body: JSON.stringify({ controlName, controlId: control.agent.id }) });
      const rows = await probe.pg<{ agent_name: string }>(
        `SELECT agent_name FROM simulate_agent_definition
          WHERE organization_id = $1 AND agent_name = ANY($2::text[])
          ORDER BY agent_name`,
        [actor.organizationId, [agentName, controlName]]);
      expect(rows.map((r) => r.agent_name)).toEqual([controlName]);
    });
  },
);
