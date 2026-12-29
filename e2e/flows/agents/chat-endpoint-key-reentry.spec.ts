import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.agentDefinitions create, detail, edit and versionDetail.
const CREATE_AGENT = '/simulate/agent-definitions/create/';
const AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
const EDIT_AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/edit/`;
const VERSION = (agentId: string, versionId: string) => `/simulate/agent-definitions/${agentId}/versions/${versionId}/`;
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx COMMIT_MESSAGE and payload(): the body the
// chat endpoint form posts.
const FORM_COMMIT_MESSAGE = 'Connected from Agents';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentConnectionsTab.tsx: the Reached at row and its Edit button.
const REACH_ROW = 'connections-reach-row';
const EDIT_BUTTON = 'connections-endpoint-edit';
// frontend/src/sections/agent-playground/connected/detail/EndpointReachEditor.tsx: the editor's fields, the message under
// an empty key and the success toast.
const URL_LABEL = 'Endpoint URL';
const KEY_LABEL = 'API key';
const KEY_NEEDED = 'Enter the API key for this endpoint, or select "Continue without an API key".';
const SAVED = 'Endpoint URL and API key saved.';
// futureagi/simulate/services/hosted_runner.py TARGET_API_KEY_ENV: the name a version holds its endpoint key under.
const ENDPOINT_KEY_NAME = 'ALK_RUNNER_TARGET_API_KEY';
const UI_READY = 60_000;

type AgentBody = { id: string; websocket_url: string | null };
type VersionBody = { id: string; api_key: string | null };
type VersionRow = { id: string; version_number: number; url: string | null; credential_names: string[] };

const lastFour = (key: string) => key.slice(-4);

test(
  'AGENT-E2E-032: moving a chat endpoint agent to a new host asks for the API key again and saves both',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-032',
      area: 'agents',
      userGoal: 'A developer whose chat agent moved to a new host changes the endpoint URL on the agent\'s Connections tab, is asked for the API key of the new host, and has both saved together',
      steps: [
        'seed a chat endpoint agent with an https URL and an API key through the Agents API, as the connect form does',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name and open it',
        'open Connections and press Edit on the endpoint',
        'type a URL on another host and see the API key field appear',
        'press Save without a key and read that the key is needed',
        'type the new key and press Save',
      ],
      backendChecks: [
        'the page\'s edit request holds exactly the new URL and the new key, and answers 200',
        'the agent has two versions: the first keeps the old URL, the second has the new URL and holds one endpoint key',
        'the agent serves the new URL, and the second version serves the new key masked, ending in its last four characters',
        'neither key is in the edit response, the agent or the version',
      ],
      browserChecks: [
        'the API key field shows once the new host is typed, and saving without a key says one is needed',
        'after the save the row shows the new URL and the page says the URL and the key are saved',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Sign-in, the agent from the list, the editor, the empty key and the save, each UI_READY, and the API and PG reads.
    test.setTimeout(6 * UI_READY);
    const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `e2e-agent32-${token}`;
    const oldUrl = `https://e2e-old-${token}.example.com/v1/chat/completions`;
    const newUrl = `https://e2e-new-${token}.example.com/v1/chat/completions`;
    const oldKey = `sk-e2e-not-real-${token}-0ld1`;
    const newKey = `sk-e2e-not-real-${token}-n3w2`;

    const agentId = await test.step('seed the agent with its first URL and key', async () => {
      const created = await actor.api.post<{ agent: AgentBody }>(CREATE_AGENT, {
        agent_type: 'text',
        agent_name: agentName,
        provider: 'others',
        languages: ['en'],
        commit_message: FORM_COMMIT_MESSAGE,
        description: `You answer billing questions for ${agentName}.`,
        websocket_url: oldUrl,
        authentication_method: 'api_key',
        api_key: oldKey,
      });
      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({ agentId: created.agent.id, agentName, oldUrl, newUrl, organizationId: actor.organizationId }, null, 2),
      });
      expect(created.agent.websocket_url).toBe(oldUrl);
      return created.agent.id;
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const reachRow = page.getByTestId(REACH_ROW);
    await test.step('open the agent\'s Connections from the Agents list', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(agentName, { timeout: UI_READY });
      await page.getByRole('grid').getByText(agentName, { exact: true }).click({ timeout: UI_READY });
      await page.getByRole('tab', { name: 'Connections', exact: true }).click({ timeout: UI_READY });
      await expect(reachRow.getByText(oldUrl, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const keyField = reachRow.getByLabel(KEY_LABEL, { exact: true });
    await test.step('ui: a URL on another host asks for the API key', async () => {
      await reachRow.getByTestId(EDIT_BUTTON).click({ timeout: UI_READY });
      const urlField = reachRow.getByLabel(URL_LABEL, { exact: true });
      await expect(urlField).toHaveValue(oldUrl, { timeout: UI_READY });
      await expect(keyField).toHaveCount(0);
      await urlField.fill(newUrl);
      await expect(keyField).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const save = reachRow.getByRole('button', { name: 'Save', exact: true });
    await test.step('ui: saving without a key says one is needed', async () => {
      await save.click({ timeout: UI_READY });
      await expect(reachRow.getByText(KEY_NEEDED, { exact: true })).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: the new key saves with the new URL', async () => {
      const edited = page.waitForResponse(
        (response) => response.request().method() === 'PUT' && new URL(response.url()).pathname === EDIT_AGENT(agentId),
        { timeout: UI_READY },
      );
      await keyField.fill(newKey);
      await save.click({ timeout: UI_READY });
      const response = await edited;
      const raw = await response.text();
      await testInfo.attach('edit-response', { contentType: 'application/json', body: raw });
      expect(response.status(), raw).toBe(200);
      expect(response.request().postDataJSON()).toEqual({ websocket_url: newUrl, api_key: newKey });
      expect(raw).not.toContain(oldKey);
      expect(raw).not.toContain(newKey);
      await expect(page.getByText(SAVED, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(reachRow.getByText(newUrl, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(reachRow.getByLabel(URL_LABEL, { exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });

    const editedVersionId = await test.step('storage: the new version has the new URL and one endpoint key', async () => {
      const versions = await probe.pg<VersionRow>(
        `SELECT v.id::text AS id, v.version_number, r.agent_payload->'config'->>'url' AS url, r.credential_names
           FROM simulate_agent_version v
           JOIN simulate_harness_agent_version_runtime r ON r.agent_version_id = v.id
          WHERE v.agent_definition_id = $1::uuid AND v.organization_id = $2::uuid AND v.deleted = false
          ORDER BY v.version_number`,
        [agentId, actor.organizationId],
      );
      await testInfo.attach('versions', { contentType: 'application/json', body: JSON.stringify(versions, null, 2) });
      expect(versions.map(({ version_number, url }) => ({ version_number, url }))).toEqual([
        { version_number: 1, url: oldUrl },
        { version_number: 2, url: newUrl },
      ]);
      expect(versions[1].credential_names).toEqual([ENDPOINT_KEY_NAME]);
      return versions[1].id;
    });

    await test.step('api: the agent serves the new URL and the new version the new key, masked', async () => {
      const agent = await actor.api.get<AgentBody>(AGENT(agentId));
      const version = await actor.api.get<VersionBody>(VERSION(agentId, editedVersionId));
      await testInfo.attach('agent-and-version', { contentType: 'application/json', body: JSON.stringify({ agent, version }, null, 2) });
      expect({ id: agent.id, websocket_url: agent.websocket_url }).toEqual({ id: agentId, websocket_url: newUrl });
      expect(version.id).toBe(editedVersionId);
      expect(lastFour(version.api_key ?? '')).toBe(lastFour(newKey));
      const served = JSON.stringify({ agent, version });
      expect(served).not.toContain(oldKey);
      expect(served).not.toContain(newKey);
    });
  },
);
