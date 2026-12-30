import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

// The one `app` container of Standalone does not poll the simulation_runner queue (docker-compose.yml
// TEMPORAL_EXCLUDED_QUEUES), so the check of a version stays pending there.
test.skip(
  process.env.E2E_STACK === 'standalone',
  'the check of an agent version runs on the simulation runner worker in the distributed E2E stack',
);

// frontend/src/utils/axios.js endpoints.agentDefinitions create, changeVersion and versionDetail.
const CREATE_AGENT = '/simulate/agent-definitions/create/';
const CHANGE_VERSION = (agentId: string) => `/simulate/agent-definitions/${agentId}/versions/change/`;
const VERSION = (agentId: string, versionId: string) => `/simulate/agent-definitions/${agentId}/versions/${versionId}/`;
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx COMMIT_MESSAGE and payload(): the body the
// chat endpoint form posts.
const FORM_COMMIT_MESSAGE = 'Connected from Agents';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentDetailLayout.jsx tabLabel: the name, then the count.
const VERSIONS_TAB = /^Versions\b/;
// frontend/src/sections/agent-playground/connected/detail/AgentVersionsTab.jsx: one entry per version, its pills and
// the message of a failed check.
const VERSION_ENTRY = 'version-entry';
const CHECK_FAILURE = 'version-check-failure';
const IN_PRODUCTION = 'In production';
const LATEST = 'Latest';
// frontend/src/sections/agent-playground/connected/detail/newVersionAction.js: the header button of an agent whose
// prompt is edited by hand.
const ADD_VERSION = 'Add version';
// frontend/src/sections/agent-playground/connected/detail/AddVersionDialog.jsx: the dialog, its prompt field, its save
// button and the toast.
const ADD_DIALOG = 'Add version v2';
const PROMPT_FIELD = 'add-version-prompt';
const SAVE = 'Save as v2';
const SAVED = 'v2 created from the new prompt';
// frontend/src/sections/agent-playground/connected/detail/SavedVersionChoice.jsx: what follows the save; the first
// button opens once the new version passed its check.
const SAVED_DIALOG = 'v2 is saved';
const USE_FOR_BUILDS = 'Use this version for builds';
const NOT_NOW = 'Not now';
// futureagi/simulate/services/hosted_runner.py TARGET_API_KEY_ENV: the name a version holds its endpoint key under.
const ENDPOINT_KEY_NAME = 'ALK_RUNNER_TARGET_API_KEY';
const UI_READY = 60_000;

type AgentBody = { id: string; websocket_url: string | null };
type VersionBody = { id: string; api_key: string | null; configuration_snapshot: { description: string | null } };
type VersionRow = {
  id: string;
  version_number: number;
  status: string;
  preflight_status: string;
  credential_names: string[];
  fingerprint_names: string[];
};

const lastFour = (key: string) => key.slice(-4);

test(
  'AGENT-E2E-036: a chat endpoint agent with an API key passes its check and keeps the key after a prompt edit',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-036',
      area: 'agents',
      userGoal: 'A developer who connected a chat endpoint with an API key sees version 1 go into production, edits the prompt, and version 2 passes its check with the same key',
      steps: [
        'seed a chat endpoint agent with an https URL and an API key through the Agents API, as the connect form does',
        'wait until version 1 has passed its check and is in production',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name, open it and open Versions',
        'press Add version, change the prompt and save it as version 2',
        'wait until version 2 can be used for builds, and close the dialog',
      ],
      backendChecks: [
        'version 1 is stored in production with a passed check, and version 2 as a draft with a passed check',
        'each version names its key as the endpoint key alone, never as a key of a voice platform',
        'the page\'s request holds the new prompt and answers 202',
        'version 2 serves the new prompt and the key masked, ending in its last four characters',
        'the key is not in the save response or version 2',
      ],
      browserChecks: [
        'version 1 shows In production without a failed check, before and after the edit',
        'version 2 can be used for builds, and shows as the latest version without a failed check',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // The check of version 1 (ASYNC_JOB), sign-in, the agent from the list and its versions, the save, the check of
    // version 2 and the list after it, each UI_READY, and the API and PG reads.
    test.setTimeout(7 * UI_READY);
    const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `e2e-agent36-${token}`;
    const url = `https://e2e-chat-${token}.example.com/v1/chat/completions`;
    const key = `sk-e2e-not-real-${token}-k3y6`;
    const firstPrompt = `You answer billing questions for ${agentName}.`;
    const newPrompt = `You answer billing and refund questions for ${agentName}.`;

    const agentId = await test.step('seed the agent with its URL and key', async () => {
      const created = await actor.api.post<{ agent: AgentBody }>(CREATE_AGENT, {
        agent_type: 'text',
        agent_name: agentName,
        provider: 'others',
        languages: ['en'],
        commit_message: FORM_COMMIT_MESSAGE,
        description: firstPrompt,
        websocket_url: url,
        authentication_method: 'api_key',
        api_key: key,
      });
      await testInfo.attach('seeded', {
        contentType: 'application/json',
        body: JSON.stringify({ agentId: created.agent.id, agentName, url, organizationId: actor.organizationId }, null, 2),
      });
      expect(created.agent.websocket_url).toBe(url);
      return created.agent.id;
    });

    const readVersions = () => probe.pg<VersionRow>(
      `SELECT v.id::text AS id, v.version_number, v.status, r.preflight_status, r.credential_names,
              ARRAY(SELECT jsonb_object_keys(r.credential_fingerprints)) AS fingerprint_names
         FROM simulate_agent_version v
         JOIN simulate_harness_agent_version_runtime r ON r.agent_version_id = v.id
        WHERE v.agent_definition_id = $1::uuid AND v.organization_id = $2::uuid AND v.deleted = false
        ORDER BY v.version_number`,
      [agentId, actor.organizationId],
    );

    await test.step('storage: version 1 passes its check and is in production', async () => {
      await expect.poll(
        async () => (await readVersions()).map(({ version_number, status, preflight_status }) => ({
          version_number, status, preflight_status,
        })),
        POLL.ASYNC_JOB,
      ).toEqual([{ version_number: 1, status: 'active', preflight_status: 'passed' }]);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    const entry = (label: string) => page.getByTestId(VERSION_ENTRY)
      .filter({ has: page.getByRole('button', { name: label, exact: true }) });
    await test.step('ui: version 1 is in production without a failed check', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(agentName, { timeout: UI_READY });
      await page.getByRole('grid').getByText(agentName, { exact: true }).click({ timeout: UI_READY });
      await page.getByRole('tab', { name: VERSIONS_TAB }).click({ timeout: UI_READY });
      await expect(entry('v1').getByText(IN_PRODUCTION, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(entry('v1').getByTestId(CHECK_FAILURE)).toHaveCount(0);
    }, { timeout: UI_READY });

    const secondId = await test.step('ui: the edited prompt saves as version 2', async () => {
      await page.getByRole('button', { name: ADD_VERSION, exact: true }).click({ timeout: UI_READY });
      const dialog = page.getByRole('dialog', { name: ADD_DIALOG, exact: true });
      const promptField = dialog.getByTestId(PROMPT_FIELD);
      await expect(promptField).toHaveValue(firstPrompt, { timeout: UI_READY });
      await promptField.fill(newPrompt);
      const changed = page.waitForResponse(
        (response) => response.request().method() === 'POST' && new URL(response.url()).pathname === CHANGE_VERSION(agentId),
        { timeout: UI_READY },
      );
      await dialog.getByRole('button', { name: SAVE, exact: true }).click({ timeout: UI_READY });
      const response = await changed;
      const raw = await response.text();
      await testInfo.attach('change-response', { contentType: 'application/json', body: raw });
      expect(response.status(), raw).toBe(202);
      expect(response.request().postDataJSON()).toEqual({ kind: 'manual', prompt: newPrompt });
      expect(raw).not.toContain(key);
      await expect(page.getByText(SAVED, { exact: true })).toBeVisible({ timeout: UI_READY });
      return (JSON.parse(raw) as { version: { id: string } }).version.id;
    }, { timeout: UI_READY });

    await test.step('ui: version 2 passes its check and can be used for builds', async () => {
      const dialog = page.getByRole('dialog', { name: SAVED_DIALOG, exact: true });
      await expect(dialog.getByRole('button', { name: USE_FOR_BUILDS, exact: true })).toBeEnabled({ timeout: UI_READY });
      await dialog.getByRole('button', { name: NOT_NOW, exact: true }).click({ timeout: UI_READY });
      await expect(dialog).toHaveCount(0, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: version 2 is the latest and version 1 stays in production', async () => {
      await expect(entry('v2').getByText(LATEST, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(entry('v2').getByTestId(CHECK_FAILURE)).toHaveCount(0);
      await expect(entry('v2').getByText(IN_PRODUCTION, { exact: true })).toHaveCount(0);
      await expect(entry('v1').getByText(IN_PRODUCTION, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(entry('v1').getByTestId(CHECK_FAILURE)).toHaveCount(0);
    }, { timeout: UI_READY });

    await test.step('storage: both checks passed and each version names the endpoint key alone', async () => {
      const versions = await readVersions();
      await testInfo.attach('versions', { contentType: 'application/json', body: JSON.stringify(versions, null, 2) });
      expect(versions.map(({ version_number, status, preflight_status, credential_names }) => ({
        version_number, status, preflight_status, credential_names,
      }))).toEqual([
        { version_number: 1, status: 'active', preflight_status: 'passed', credential_names: [ENDPOINT_KEY_NAME] },
        { version_number: 2, status: 'draft', preflight_status: 'passed', credential_names: [ENDPOINT_KEY_NAME] },
      ]);
      expect(versions[1].id).toBe(secondId);
      expect(versions[1].fingerprint_names).toEqual([ENDPOINT_KEY_NAME]);
    });

    await test.step('api: version 2 serves the new prompt and the same key, masked', async () => {
      const version = await actor.api.get<VersionBody>(VERSION(agentId, secondId));
      const served = JSON.stringify(version, null, 2);
      await testInfo.attach('second-version', { contentType: 'application/json', body: served });
      expect(served).not.toContain(key);
      expect({
        id: version.id, prompt: version.configuration_snapshot.description, keyEnd: lastFour(version.api_key ?? ''),
      }).toEqual({ id: secondId, prompt: newPrompt, keyEnd: lastFour(key) });
    });
  },
);
