import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';

// When agent reading is off (Standalone leaves HARNESS_AGENT_READING_ENABLED unset),
// useConnectAgentPath() routes Agents › Connect to Build environment (?tab=build)
// instead of /dashboard/agents/connect. Reading-off ConnectAgentPage states are
// covered in frontend ConnectAgentPage.test.jsx.
test.skip(
  process.env.E2E_STACK === 'standalone',
  'Agents › Connect routes to /dashboard/agents/connect only when agent reading is enabled on the distributed stack',
);

// frontend/src/utils/axios.js endpoints.agentDefinitions.connectAvailability.
const AVAILABILITY_PATH = '/simulate/agents/connect/availability/';
// frontend/src/sections/agent-playground/connect/SdkFrameworks.jsx headings.
const SUPPORTED_HEADING = 'Supported now · connect via GitHub or folder upload';
const COMING_SOON_HEADING = 'Coming soon';
// frontend/src/sections/simulate/environments/buildDrawer/starts/fromCode.js snippets.
const CLI_CREATE_SNIPPET = 'fagi sim env create --repo . --name my-environment --count 10 --yes --wait';
const PYTHON_IMPORT_SNIPPET = 'from fi import Client';
const UI_READY = 60_000;

// futureagi/simulate/views/agent_connect.py (AgentConnectAvailabilityView).
interface AvailabilityPayload {
  reading_enabled: boolean;
}

test(
  'AGENT-E2E-013: New agent shows supported and coming-soon frameworks with SDK snippets and opens the GitHub drawer',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-013',
      area: 'agents',
      userGoal:
        'A developer signs in, opens Agents › New agent, views SDK snippets and supported vs coming-soon frameworks, opens the GitHub drawer from a supported framework, and searches a coming-soon framework',
      steps: [
        'sign in through /auth/jwt/login',
        'open Agents from the sidebar, wait for connect availability, and click New agent › Connect agents',
        'see Supported now and Coming soon framework groups plus the CLI snippet, then toggle to Python SDK',
        'click Connect LangGraph to open the GitHub drawer and close it',
        'search Mastra and see Coming soon with no Connect Mastra button',
      ],
      backendChecks: [
        'GET /simulate/agents/connect/availability/ answers 200 with reading_enabled: true',
      ],
    }),
  },
  async ({ page, actor }, testInfo) => {
    // Five UI_READY (60s) stages plus worker actor setup can outrun the 120s
    // default on a loaded stack; raise the ceiling so a stuck step reports itself.
    test.setTimeout(360_000);

    await test.step('sign in through the login page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('open Agents › New agent and verify connect availability', async () => {
      // AgentsLanding mounts CreateAgentsButton -> useConnectAgentPath() ->
      // useConnectAvailability() (staleTime: Infinity), so the GET fires when
      // opening Agents and must resolve before Connect agents navigates.
      const availabilityPromise = page.waitForResponse(
        (r) =>
          r.request().method() === 'GET' &&
          new URL(r.url()).pathname.endsWith(AVAILABILITY_PATH),
        { timeout: UI_READY },
      );
      await page
        .getByRole('navigation')
        .getByRole('link', { name: 'Agents', exact: true })
        .click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connected$/, {
        timeout: UI_READY,
      });
      const response = await availabilityPromise;
      const body = await response.text();
      await testInfo.attach('connect-availability', {
        contentType: 'application/json',
        body,
      });
      expect(response.status(), body).toBe(200);
      const parsed = JSON.parse(body) as AvailabilityPayload;
      expect(parsed.reading_enabled, body).toBe(true);

      await page.getByRole('button', { name: 'New agent', exact: true }).click();
      await page.getByRole('menuitem', { name: /Connect agents/i }).click();
      await expect(page).toHaveURL(/\/dashboard\/agents\/connect$/, {
        timeout: UI_READY,
      });
    }, { timeout: UI_READY });

    const supportedGroup = page.getByRole('group', { name: SUPPORTED_HEADING });
    const comingSoonGroup = page.getByRole('group', { name: COMING_SOON_HEADING });

    await test.step('verify framework groups and CLI / Python SDK snippet toggle', async () => {
      await expect(supportedGroup).toBeVisible({ timeout: UI_READY });
      // Coming soon starts collapsed; open it to see its group.
      await expect(comingSoonGroup).toBeHidden({ timeout: UI_READY });
      await page.getByRole('button', { name: /^Coming soon/ }).click();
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
