import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { AGENT_SOURCE_DIR, AGENT_SOURCE_NAME } from '../../lib/agent-source';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

test.skip(process.env.E2E_STACK === 'standalone', 'agent reading runs on worker-reading and mock-daytona in the distributed E2E stack');

// frontend/src/api/harness/harness.js sourcesPath and preflightPath.
const SOURCES_PATH = '/simulate/api/harness-jobs/sources/';
const PREFLIGHT_PATH = '/simulate/api/harness-jobs/preflight/';
// frontend/src/utils/axios.js endpoints.agentDefinitions.connect and connectAvailability.
const CONNECT_PATH = '/simulate/agents/connect/';
const AVAILABILITY_PATH = '/simulate/agents/connect/availability/';
// e2e/stack/mock-daytona/server.mjs SCAN: the one agent every scan finds, its entry and the entry
// options it offers (e2e/fixtures/agent-source holds both files).
const FOUND_AGENT = 'support_agent';
const SCAN_ENTRY = 'main.py';
const PICKED_ENTRY = 'server.py';
// frontend/src/sections/agent-playground/connect/entryFile.js ENTRY_REASON_LABELS and ENTRY_PATH_ERROR.
const OFFERED = [`${SCAN_ENTRY}picked by the scan`, `${PICKED_ENTRY}Dockerfile start command`];
const PATH_ERROR = 'Enter a relative file path, like src/server.ts. Leave out a leading / and any .. folder.';
// frontend/src/sections/agent-playground/connect/UploadConnectFlow.jsx: rootLabel of the scan card.
const SCAN_CARD_LINE = `the whole folder · ${SCAN_ENTRY}`;
// frontend/src/sections/agent-playground/connect/ConnectAgentSteps.jsx AgentDetails: the Name
// field's label is not linked to its input, so its placeholder is the only stable handle.
const NAME_PLACEHOLDER = 'Support agent';
const UI_READY = 60_000;

test(
  'AGENT-E2E-017: connecting an uploaded folder lets the developer pick another entry file and the agent keeps it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-017',
      area: 'agents',
      userGoal:
        'A developer uploads an agent folder, sees the entry file the scan picked, switches it to another file the scan offered, and the connected agent is stored with that entry',
      steps: [
        'sign in through /auth/jwt/login',
        'open Agents from the sidebar and click New agent › Connect agents',
        'upload the agent folder and see the found agent with the scan entry',
        'pick the agent and continue to the connect form',
        'see the folder and the scan entry on the source line and the offered entries with their reasons',
        'type a path that climbs out of the folder and see preflight held back',
        'pick the Dockerfile start command entry, name the agent and run preflight',
        'connect the agent and land on its page',
      ],
      backendChecks: [
        'the preflight request the page sent names the picked entry in metadata.agent_entry',
        'the connect request the page sent names the picked entry',
        'the PG simulate_harness_agent_version_runtime row of the connected agent stores the picked entry in agent_payload',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(360_000);
    const agentName = `e2e-agent17-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    await test.step('sign in through the login page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open Agents › New agent › Connect agents', async () => {
      const availability = page.waitForResponse(
        (r) => r.request().method() === 'GET' && new URL(r.url()).pathname.endsWith(AVAILABILITY_PATH),
        { timeout: UI_READY },
      );
      await page.getByRole('navigation').getByRole('link', { name: 'Agents', exact: true }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected$/, { timeout: UI_READY });
      await availability;
      await page.getByRole('button', { name: 'New agent', exact: true }).click();
      await page.getByRole('menuitem', { name: /Connect agents/i }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect$/, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('upload the folder and see the agent with the scan entry', async () => {
      const uploaded = page.waitForResponse(
        (r) => r.url().endsWith(SOURCES_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await page.locator('input[type="file"][webkitdirectory]').setInputFiles(AGENT_SOURCE_DIR);
      const response = await uploaded;
      expect(response.status()).toBe(201);
      const { source_id: sourceId } = (await response.json()) as { source_id: string };
      await testInfo.attach('seeded-source', { contentType: 'application/json',
        body: JSON.stringify({ sourceId, agentName, organizationId: actor.organizationId }) });

      await expect(page.getByText('We found 1 agent')).toBeVisible({ timeout: UI_READY + POLL.ASYNC_JOB.timeout });
      const card = page.getByTestId(`found-agent-${FOUND_AGENT}`);
      await expect(card.getByText(SCAN_CARD_LINE, { exact: true })).toBeVisible({ timeout: UI_READY });
      await card.getByRole('radio').check();
      await page.getByRole('button', { name: 'Continue' }).click();
    }, { timeout: UI_READY * 2 + POLL.ASYNC_JOB.timeout });

    const picker = page.getByTestId('entry-picker');
    const entryInput = picker.getByRole('combobox');

    await test.step('the form shows the scan entry and the entries offered', async () => {
      await expect(page.getByTestId('form-source-line'))
        .toHaveText(`${AGENT_SOURCE_NAME} · ${SCAN_ENTRY} · Change`, { timeout: UI_READY });
      await expect(entryInput).toHaveValue(SCAN_ENTRY);
      await entryInput.click();
      await expect(page.getByRole('option')).toHaveText(OFFERED, { timeout: UI_READY });
      await page.keyboard.press('Escape');
    }, { timeout: UI_READY });

    await test.step('a path that climbs out of the folder holds preflight back', async () => {
      await entryInput.fill(`../${PICKED_ENTRY}`);
      await expect(picker.getByText(PATH_ERROR, { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole('button', { name: 'Run preflight' })).toBeDisabled();
    }, { timeout: UI_READY });

    await test.step('pick the Dockerfile start command entry', async () => {
      await entryInput.fill('');
      await entryInput.click();
      await page.getByRole('option', { name: new RegExp(`^${PICKED_ENTRY.replace('.', '\\.')}`) }).click();
      await expect(entryInput).toHaveValue(PICKED_ENTRY);
      await expect(page.getByTestId('form-source-line'))
        .toHaveText(`${AGENT_SOURCE_NAME} · ${PICKED_ENTRY} · Change`);
      await expect(picker.getByText(PATH_ERROR, { exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });

    await test.step('name it and run preflight with the picked entry', async () => {
      const nameField = page.getByPlaceholder(NAME_PLACEHOLDER, { exact: true });
      await nameField.fill(agentName);
      await expect(nameField).toHaveValue(agentName);
      const checked = page.waitForRequest(
        (r) => r.url().endsWith(PREFLIGHT_PATH) && r.method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Run preflight' }).click();
      const body = (await checked).postDataJSON() as { metadata?: { agent_entry?: string } };
      await testInfo.attach('preflight-request', { contentType: 'application/json', body: JSON.stringify(body) });
      expect(body.metadata?.agent_entry).toBe(PICKED_ENTRY);
    }, { timeout: UI_READY });

    await test.step('connect the agent with the picked entry', async () => {
      const connect = page.getByRole('button', { name: 'Connect agent' });
      await expect(connect).toBeEnabled({ timeout: UI_READY });
      const sent = page.waitForRequest(
        (r) => new URL(r.url()).pathname.endsWith(CONNECT_PATH) && r.method() === 'POST', { timeout: UI_READY });
      await connect.click();
      const body = (await sent).postDataJSON() as { entry?: string; name?: string };
      await testInfo.attach('connect-request', { contentType: 'application/json', body: JSON.stringify(body) });
      expect({ entry: body.entry, name: body.name }).toEqual({ entry: PICKED_ENTRY, name: agentName });
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected\/[0-9a-f-]{36}/, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('the connected agent stores the picked entry', async () => {
      const rows = await probe.pg<{ entry: string | null }>(
        `SELECT r.agent_payload->>'entry' AS entry
           FROM simulate_harness_agent_version_runtime r
           JOIN simulate_agent_definition d ON d.id = r.agent_definition_id
          WHERE d.organization_id = $1 AND d.agent_name = $2 AND d.deleted = false`,
        [actor.organizationId, agentName]);
      await testInfo.attach('connected-runtime', { contentType: 'application/json', body: JSON.stringify(rows) });
      expect(rows.map((r) => r.entry)).toEqual([PICKED_ENTRY]);
    });
  },
);
