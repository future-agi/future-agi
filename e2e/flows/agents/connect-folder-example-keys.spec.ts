import { fileURLToPath } from 'node:url';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';

test.skip(process.env.E2E_STACK === 'standalone', 'agent reading runs on worker-reading and mock-daytona in the distributed E2E stack');

// e2e/fixtures/agent-source-with-examples: the agent-source fixture plus example and doc scripts.
const SOURCE_DIR = fileURLToPath(new URL('../../fixtures/agent-source-with-examples', import.meta.url));
const SOURCE_NAME = 'agent-source-with-examples';
// e2e/fixtures/agent-source-with-examples/examples/other_agent.py and docs/quickstart.py.
const EXAMPLE_KEY = 'GROQ_API_KEY';
const DOC_KEY = 'MISTRAL_API_KEY';
// frontend/src/api/harness/harness.js sourcesPath and preflightPath.
const SOURCES_PATH = '/simulate/api/harness-jobs/sources/';
const PREFLIGHT_PATH = '/simulate/api/harness-jobs/preflight/';
// frontend/src/utils/axios.js endpoints.agentDefinitions.connectAvailability.
const AVAILABILITY_PATH = '/simulate/agents/connect/availability/';
// e2e/stack/mock-daytona/server.mjs: the one agent every scan finds.
const FOUND_AGENT = 'support_agent';
// frontend/src/sections/agent-playground/connect/ConnectAgentSteps.jsx AgentDetails: the Name
// field's label is not linked to its input, so its placeholder is the only stable handle.
const NAME_PLACEHOLDER = 'Support agent';
const UI_READY = 60_000;

interface PreflightResponse {
  ready_to_submit: boolean;
  credentials: { requirements: { environment_name: string; required: boolean; status: string }[] };
}

test(
  'AGENT-E2E-019: connecting a folder with example and doc scripts asks only for the keys the agent reads',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-019',
      area: 'agents',
      userGoal:
        'A developer connects an agent from a folder that also holds example and doc scripts, and preflight asks only for the keys the agent\'s own code reads before Connect enables',
      steps: [
        'sign in through /auth/jwt/login',
        'open Agents from the sidebar and click New agent › Connect agents',
        'choose the agent folder with examples/ and docs/ scripts and wait for the upload',
        'pick the agent found and continue',
        'name it and run preflight',
        'see preflight pass without asking for the keys only the example and doc scripts read',
        'connect the agent and land on its page',
      ],
      backendChecks: [
        'the preflight response the page received is ready to submit and names neither the example key nor the doc key',
        'the scan of the uploaded folder reached found in PG simulate_agent_scan, scoped to the actor org',
        'exactly one PG simulate_agent_definition row has the minted name in the actor org after Connect',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // 4 UI_READY browser steps (240s) + one ASYNC_JOB scan wait (60s) + 60s headroom.
    test.setTimeout(360_000);
    const agentName = `e2e-agent19-${testInfo.workerIndex}-${Date.now().toString(36)}`;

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

    let sourceId = '';
    await test.step('upload the agent folder', async () => {
      const uploaded = page.waitForResponse(
        (r) => r.url().endsWith(SOURCES_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await page.locator('input[type="file"][webkitdirectory]').setInputFiles(SOURCE_DIR);
      const response = await uploaded;
      expect(response.status()).toBe(201);
      sourceId = (await response.json()).source_id;
      await testInfo.attach('seeded-source', { contentType: 'application/json',
        body: JSON.stringify({ sourceId, agentName, organizationId: actor.organizationId }) });
    }, { timeout: UI_READY });

    await test.step('pick the agent found in the folder, then continue', async () => {
      await expect(page.getByText('We found 1 agent')).toBeVisible({ timeout: UI_READY });
      await page.getByText(FOUND_AGENT, { exact: true }).click();
      await page.getByRole('button', { name: 'Continue' }).click();
    }, { timeout: UI_READY + POLL.ASYNC_JOB.timeout });

    await test.step('scan reached found in storage', async () => {
      const rows = await probe.pg<{ status: string }>(
        `SELECT status FROM simulate_agent_scan
          WHERE organization_id = $1 AND source->>'archive_artifact_id' = $2`,
        [actor.organizationId, sourceId]);
      expect(rows.map((r) => r.status)).toEqual(['found']);
    });

    let preflight: PreflightResponse | undefined;
    await test.step('name it and run preflight', async () => {
      const nameField = page.getByPlaceholder(NAME_PLACEHOLDER, { exact: true });
      await expect(nameField).toHaveValue(SOURCE_NAME, { timeout: UI_READY });
      await nameField.fill(agentName);
      await expect(nameField).toHaveValue(agentName);
      const checked = page.waitForResponse(
        (r) => r.url().endsWith(PREFLIGHT_PATH) && r.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Run preflight' }).click();
      const response = await checked;
      const body = await response.text();
      await testInfo.attach('preflight', { contentType: 'application/json', body });
      expect(response.status(), body).toBe(200);
      preflight = JSON.parse(body);
    }, { timeout: UI_READY });

    await test.step('preflight does not ask for the example or doc keys', async () => {
      expect(preflight?.ready_to_submit).toBe(true);
      const keys = preflight?.credentials.requirements.map((r) => r.environment_name) ?? [];
      expect(keys).not.toContain(EXAMPLE_KEY);
      expect(keys).not.toContain(DOC_KEY);
      await expect(page.getByText(EXAMPLE_KEY)).toHaveCount(0);
      await expect(page.getByText(DOC_KEY)).toHaveCount(0);
    });

    await test.step('connect the agent', async () => {
      const connect = page.getByRole('button', { name: 'Connect agent' });
      await expect(connect).toBeEnabled({ timeout: UI_READY });
      await connect.click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected\/[0-9a-f-]{36}/, { timeout: UI_READY });
      await expect(page.getByText(agentName, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('one agent definition with the minted name', async () => {
      const rows = await probe.pg<{ id: string }>(
        `SELECT id FROM simulate_agent_definition
          WHERE organization_id = $1 AND agent_name = $2 AND deleted = false`,
        [actor.organizationId, agentName]);
      expect(rows).toHaveLength(1);
      await testInfo.attach('connected-agent', { contentType: 'application/json', body: JSON.stringify(rows[0]) });
    });
  },
);
