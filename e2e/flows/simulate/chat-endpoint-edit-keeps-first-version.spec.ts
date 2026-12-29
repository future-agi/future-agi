import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import { putVersionInProduction } from './chat-endpoint-edit-keeps-first-version.seed';

// The one `app` container of Standalone does not poll the simulation_runner queue (docker-compose.yml
// TEMPORAL_EXCLUDED_QUEUES), so the check of a version stays pending there.
test.skip(
  process.env.E2E_STACK === 'standalone',
  'the check of an agent version runs on the simulation runner worker in the distributed E2E stack',
);

// frontend/src/utils/axios.js endpoints.agentDefinitions create, detail, edit and versionDetail.
const CREATE_AGENT = '/simulate/agent-definitions/create/';
const AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/`;
const EDIT_AGENT = (agentId: string) => `/simulate/agent-definitions/${agentId}/edit/`;
const VERSION = (agentId: string, versionId: string) => `/simulate/agent-definitions/${agentId}/versions/${versionId}/`;
// frontend/src/sections/agent-playground/connect/PlatformConnectFlow.jsx COMMIT_MESSAGE and payload(): the body the
// chat endpoint form posts.
const FORM_COMMIT_MESSAGE = 'Connected from Agents';
// futureagi/simulate/models/harness_versioning.py HarnessAgentVersionRuntime.PreflightStatus.PENDING.
const CHECK_PENDING = 'pending';
// frontend/src/sections/agent-playground/connected/ConnectedAgentsView.jsx FormSearchField placeholder.
const SEARCH_PLACEHOLDER = 'Search';
// frontend/src/sections/agent-playground/connected/detail/AgentDetailLayout.jsx tabLabel: the name, then the count.
const VERSIONS_TAB = /^Versions\b/;
// frontend/src/sections/agent-playground/connected/detail/AgentVersionsTab.jsx: one entry per version.
const VERSION_ENTRY = 'version-entry';
// frontend/src/sections/agent-playground/connected/detail/ConfigCompareCard.jsx: the section, and a changed setting's
// row, which reads its key, the kind of change, the older value, an arrow and the newer value.
const COMPARE_SECTION = 'Compare';
const CHANGED_URL_ROW = (olderUrl: string, newerUrl: string) => `websocket_urlmodified${olderUrl}→${newerUrl}`;
// futureagi/simulate/services/harness_agent_versions.py _changed_settings and _summary: how a note names a new URL.
const URL_CHANGED = 'Endpoint URL changed';
const UI_READY = 60_000;

type AgentBody = { id: string; websocket_url: string | null };
type VersionBody = { id: string; api_key: string | null; configuration_snapshot: { websocket_url: string | null } };
type VersionRow = { id: string; version_number: number; preflight_status: string; url: string | null };

const lastFour = (key: string) => key.slice(-4);

test(
  'SIM-E2E-148: changing a chat endpoint agent\'s URL and API key makes version 2 and leaves version 1 with its own',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-148',
      area: 'simulate',
      userGoal: 'A developer moves a connected chat agent to a new endpoint with a new API key, and version 1 still shows the endpoint and the key it was tested with, beside version 2 with the new ones',
      steps: [
        'seed a chat endpoint agent with an https URL and an API key through the Agents API, as the connect form does',
        'wait until the check of version 1 has ended, with any answer, and put version 1 in production with a seed script',
        'save a URL on another host and a new API key through the agent\'s edit API, with the body the page sends',
        'sign in through the sign-in page',
        'open Agents from the sidebar, search the agent by its minted name and open it',
        'open Versions and read what changed between version 1 and version 2',
      ],
      backendChecks: [
        'version 1 serves the old URL and the old key masked, ending in its last four characters',
        'version 2 serves the new URL and the new key masked, ending in its last four characters',
        'the agent serves the new URL, and each version is stored with its own URL',
        'neither key is in the edit response, the agent or the versions',
      ],
      browserChecks: [
        'the note of version 2 says the endpoint URL changed',
        'Compare shows the URL changed from the old one to the new one',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // The check of version 1 (ASYNC_JOB), the seed script, sign-in, the agent from the list and its versions, each
    // UI_READY, and the API and PG reads.
    test.setTimeout(6 * UI_READY);
    const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const agentName = `e2e-sim148-${token}`;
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

    const readVersions = () => probe.pg<VersionRow>(
      `SELECT v.id::text AS id, v.version_number, r.preflight_status, r.agent_payload->'config'->>'url' AS url
         FROM simulate_agent_version v
         JOIN simulate_harness_agent_version_runtime r ON r.agent_version_id = v.id
        WHERE v.agent_definition_id = $1::uuid AND v.organization_id = $2::uuid AND v.deleted = false
        ORDER BY v.version_number`,
      [agentId, actor.organizationId],
    );

    await test.step('put version 1 in production once its check has ended', async () => {
      await expect.poll(
        async () => (await readVersions()).map(({ version_number, preflight_status }) => ({
          version_number, ended: preflight_status !== CHECK_PENDING,
        })),
        POLL.ASYNC_JOB,
      ).toEqual([{ version_number: 1, ended: true }]);
      const [first] = await readVersions();
      const seeded = putVersionInProduction({
        organizationId: actor.organizationId, agentId, agentVersionId: first.id,
      });
      expect(seeded).toEqual({ status: 'active' });
    });

    await test.step('save the new URL and key on the agent', async () => {
      const edited = await actor.api.put<unknown>(EDIT_AGENT(agentId), { websocket_url: newUrl, api_key: newKey });
      const served = JSON.stringify(edited);
      expect(served).not.toContain(oldKey);
      expect(served).not.toContain(newKey);
    });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open the agent\'s Versions from the Agents list', async () => {
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click({ timeout: UI_READY });
      await page.getByPlaceholder(SEARCH_PLACEHOLDER).fill(agentName, { timeout: UI_READY });
      await page.getByRole('grid').getByText(agentName, { exact: true }).click({ timeout: UI_READY });
      await page.getByRole('tab', { name: VERSIONS_TAB }).click({ timeout: UI_READY });
      await expect(page.getByTestId(VERSION_ENTRY)).toHaveCount(2, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: version 2 changed the URL and version 1 keeps the old one', async () => {
      const second = page.getByTestId(VERSION_ENTRY).filter({ has: page.getByRole('button', { name: 'v2', exact: true }) });
      await expect(second).toContainText(URL_CHANGED, { timeout: UI_READY });
      await expect(page.getByRole('region', { name: COMPARE_SECTION, exact: true }))
        .toContainText(CHANGED_URL_ROW(oldUrl, newUrl), { timeout: UI_READY });
    }, { timeout: UI_READY });

    const [firstId, secondId] = await test.step('storage: each version is stored with its own URL', async () => {
      const versions = await readVersions();
      await testInfo.attach('versions', { contentType: 'application/json', body: JSON.stringify(versions, null, 2) });
      expect(versions.map(({ version_number, url }) => ({ version_number, url }))).toEqual([
        { version_number: 1, url: oldUrl },
        { version_number: 2, url: newUrl },
      ]);
      return versions.map(({ id }) => id);
    });

    await test.step('api: version 1 keeps its URL and key, version 2 and the agent have the new ones', async () => {
      const agent = await actor.api.get<AgentBody>(AGENT(agentId));
      const first = await actor.api.get<VersionBody>(VERSION(agentId, firstId));
      const second = await actor.api.get<VersionBody>(VERSION(agentId, secondId));
      const served = JSON.stringify({ agent, first, second }, null, 2);
      await testInfo.attach('agent-and-versions', { contentType: 'application/json', body: served });
      expect(served).not.toContain(oldKey);
      expect(served).not.toContain(newKey);
      expect({ id: agent.id, websocket_url: agent.websocket_url }).toEqual({ id: agentId, websocket_url: newUrl });
      expect([first, second].map((version) => ({
        id: version.id,
        url: version.configuration_snapshot.websocket_url,
        keyEnd: lastFour(version.api_key ?? ''),
      }))).toEqual([
        { id: firstId, url: oldUrl, keyEnd: lastFour(oldKey) },
        { id: secondId, url: newUrl, keyEnd: lastFour(newKey) },
      ]);
    });
  },
);
