import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Standalone leaves HARNESS_AGENT_READING_ENABLED unset (false), while Distributed
// sets it to true in e2e/stack/docker-compose.e2e.yml.
const STANDALONE = process.env.E2E_STACK === 'standalone';

// frontend/src/routes/sections/dashboard.jsx (agents › connect).
const CONNECT_PATH = '/dashboard/agents/connect';
// frontend/src/utils/axios.js endpoints.agentDefinitions.connectAvailability.
const AVAILABILITY_PATH = '/simulate/agents/connect/availability/';
// frontend/src/sections/agent-playground/connect/SdkFrameworks.jsx headings.
const SUPPORTED_HEADING = 'Supported now · connect via GitHub or folder upload';
const COMING_SOON_HEADING = 'Coming soon';
// frontend/src/sections/agent-playground/connect/ConnectAgentPage.jsx (mirrors useConnectWays.js).
const READING_OFF_NOTE = 'Code connections are unavailable because agent reading is turned off.';
// frontend/src/sections/simulate/environments/buildDrawer/starts/fromCode.js snippets.
const CLI_CREATE_SNIPPET = 'fagi sim env create --repo . --name my-environment --count 10 --yes --wait';
const PYTHON_IMPORT_SNIPPET = 'from fi import Client';
const UI_READY = 60_000;

interface AvailabilityPayload {
  reading_enabled?: boolean;
  result?: { reading_enabled?: boolean };
}

test(
  'AGENT-E2E-012: New agent shows supported and coming-soon frameworks with SDK snippets and gates code frameworks on reading availability',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-012',
      area: 'agents',
      userGoal:
        'A developer opens New agent, views SDK snippets and supported vs coming-soon frameworks, connects a supported framework when reading is enabled (or sees it disabled when off), and searches a coming-soon framework',
      steps: [
        'open Agents › New agent and wait for connect availability',
        'see Supported now and Coming soon framework groups plus the CLI snippet, then toggle to Python SDK',
        'on Distributed, click Connect LangGraph to open the GitHub drawer and close it; on Standalone, see the reading-off note and Connect LangGraph disabled in grid and search',
        'search Mastra and see Coming soon with no Connect Mastra button',
      ],
      backendChecks: [
        'GET /simulate/agents/connect/availability/ answers 200 with reading_enabled matching the stack (true on distributed, false on standalone)',
      ],
    }),
  },
  async ({ page }, testInfo) => {
    await test.step('open New agent and verify connect availability', async () => {
      const availabilityPromise = page.waitForResponse(
        (r) =>
          r.request().method() === 'GET' &&
          new URL(r.url()).pathname.endsWith(AVAILABILITY_PATH),
        { timeout: UI_READY },
      );
      await page.goto(CONNECT_PATH, { waitUntil: 'domcontentloaded' });
      const response = await availabilityPromise;
      const body = await response.text();
      await testInfo.attach('connect-availability', {
        contentType: 'application/json',
        body,
      });
      expect(response.status(), body).toBe(200);
      const parsed = JSON.parse(body) as AvailabilityPayload;
      const readingEnabled =
        parsed.result !== undefined
          ? parsed.result.reading_enabled
          : parsed.reading_enabled;
      expect(readingEnabled, body).toBe(!STANDALONE);
    }, { timeout: UI_READY });

    const supportedGroup = page.getByRole('group', { name: SUPPORTED_HEADING });
    const comingSoonGroup = page.getByRole('group', { name: COMING_SOON_HEADING });

    await test.step('verify framework groups and CLI / Python SDK snippet toggle', async () => {
      await expect(supportedGroup).toBeVisible({ timeout: UI_READY });
      await expect(comingSoonGroup).toBeVisible({ timeout: UI_READY });
      await expect(page.getByText(CLI_CREATE_SNIPPET)).toBeVisible({ timeout: UI_READY });
      await page.getByRole('button', { name: 'Python SDK', exact: true }).click();
      await expect(page.getByText(PYTHON_IMPORT_SNIPPET)).toBeVisible({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const searchInput = page.getByLabel('Search ways to connect', { exact: true });
    const langGraphButton = supportedGroup.getByRole('button', {
      name: 'Connect LangGraph',
      exact: true,
    });

    if (!STANDALONE) {
      await test.step('clicking Connect LangGraph opens the GitHub drawer and closes cleanly', async () => {
        await expect(langGraphButton).toBeEnabled({ timeout: UI_READY });
        await langGraphButton.click();
        await expect(page).toHaveURL(/\/dashboard\/agents\/connect\?source=github$/, {
          timeout: UI_READY,
        });
        const drawer = page
          .locator('.MuiDrawer-paper:visible')
          .filter({ has: page.getByText('GitHub', { exact: true }) });
        await expect(drawer).toBeVisible({ timeout: UI_READY });
        await drawer.getByRole('button', { name: 'Close', exact: true }).click();
        await expect(page).toHaveURL(/\/dashboard\/agents\/connect$/, {
          timeout: UI_READY,
        });
        await expect(drawer).toBeHidden({ timeout: UI_READY });
      }, { timeout: UI_READY });
    } else {
      await test.step('with agent reading off, Connect LangGraph is disabled in grid and search', async () => {
        await expect(page.getByText(READING_OFF_NOTE, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(langGraphButton).toBeDisabled({ timeout: UI_READY });
        await searchInput.fill('LangGraph');
        const searchLangGraph = page.getByRole('button', {
          name: 'Connect LangGraph',
          exact: true,
        });
        await expect(searchLangGraph).toBeDisabled({ timeout: UI_READY });
        await expect(
          searchLangGraph.getByText(READING_OFF_NOTE, { exact: true }),
        ).toBeVisible({ timeout: UI_READY });
        await searchInput.fill('');
      }, { timeout: UI_READY });
    }

    await test.step('searching Mastra shows Coming soon with no Connect Mastra button', async () => {
      await searchInput.fill('Mastra');
      const mastraRow = page.getByRole('listitem', { name: 'Mastra', exact: true });
      await expect(mastraRow).toBeVisible({ timeout: UI_READY });
      await expect(
        mastraRow.getByText('Coming soon', { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(
        page.getByRole('button', { name: 'Connect Mastra', exact: true }),
      ).toHaveCount(0);
    }, { timeout: UI_READY });
  },
);
