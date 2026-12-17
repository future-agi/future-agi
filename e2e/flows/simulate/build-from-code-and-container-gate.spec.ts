import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { exactPath } from '../../lib/url';

// Coverage this flow does not claim, and what covers it instead:
// - Full container-image inspect/review/prove/publish lifecycle against a live registry:
//   futureagi/simulate/tests/test_harness_image_worlds.py (backend integration) and
//   frontend/src/sections/simulate/environments/buildDrawer/__tests__/ContainerImageForm.test.jsx.
//   Both HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED and VITE_CONTAINER_IMAGE_WORLDS_ENABLED
//   are enabled by default; this E2E flow verifies the unconditionally live "Build from code"
//   drawer AND the default-on "From your container image" entry point and API surface.

// One browser action's first-paint budget (see e2e/README.md "UI_READY").
const UI_READY = 60_000;

// Pinned from frontend/src/routes/paths.js and EnvironmentsHome.jsx.
const ENVIRONMENTS = '/dashboard/simulate/environments';
const MCP_SETTINGS_PATH = '/dashboard/settings/mcp-server';

// Pinned from frontend/src/sections/simulate/environments/buildDrawer/starts/FromCodeForm.jsx
// and frontend/src/sections/simulate/environments/buildDrawer/starts/fromCode.js.
const FROM_CODE_MODES = ['CLI', 'Python SDK', 'Connect with MCP'];
const CLI_NEEDS = 'Needs @future-agi/cli 0.3.1+.';
const CLI_INSTALL_CMD = 'npm install -g @future-agi/cli && fagi auth login';
const CLI_CREATE_CMD =
  'fagi sim env create --repo . --name my-environment --count 10 --yes --wait';
const CLI_RUN_CMD =
  'fagi sim run --env <env-id> --suite <suite-version-id> --trials 3 --yes --wait --fail-under 0.9';
const PYTHON_NEEDS = 'Needs futureagi 0.9.0+ (pip install --upgrade futureagi).';
const MCP_ADD_CMD =
  'claude mcp add futureagi --transport http https://api.futureagi.com/mcp';

// Pinned from futureagi/simulate/urls.py and views/harness_image_world.py.
const IMAGE_WORLDS_LIST = '/simulate/api/harness-image-worlds/';
const IMAGE_WORLDS_INSPECT = '/simulate/api/harness-image-worlds/inspect/';

test(
  'SIM-E2E-091: Empty My environments tab shows Build options inline, Build from code shows verified CLI/Python/MCP setup, and container image worlds are enabled by default',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-091',
      area: 'simulate',
      userGoal:
        'A developer opening an empty Environments tab sees the Build environment options directly inline with no redundant Build buttons, sees From your container image enabled by default, opens Build from code across CLI, Python SDK, and Connect with MCP with verified commands, and can reach the container image worlds API while unsupported runtimes fail validation without writing rows',
      steps: [
        'open /dashboard/simulate/environments on a fresh empty workspace',
        'verify Build options render inline with outlined Open setup and From your container image (outlined Inspect an image), and no Build environment / Build an environment buttons',
        'click Open setup and inspect the CLI tab',
        'switch to Python SDK and verify the futureagi>=0.9.0 snippet',
        'switch to Connect with MCP and verify MCP command, Settings link, and personal-key prompt',
        'reload ?build=from-code directly to verify deep-linking',
        'call GET /simulate/api/harness-image-worlds/ and POST /simulate/api/harness-image-worlds/inspect/ through the API',
      ],
      browserChecks: [
        'empty My environments tab renders Build from code (outlined Open setup) and From your container image (outlined Inspect an image) inline, and omits both Build environment and Build an environment buttons',
        'clicking Open setup updates the URL to ?build=from-code and renders the exact mode toggle [CLI, Python SDK, Connect with MCP]',
        'CLI tab shows verified @future-agi/cli 0.3.1+ commands and no legacy brew/Planned placeholders',
        'Python SDK tab shows verified futureagi 0.9.0+ client.simulation.* calls and no legacy client.sim.environments placeholder',
        'Connect with MCP tab shows claude mcp add futureagi, Settings → MCP Server linking to /dashboard/settings/mcp-server, and the fagi sim env create prompt',
        'navigating directly to /dashboard/simulate/environments?build=from-code opens the From code panel',
      ],
      backendChecks: [
        'GET /simulate/api/harness-image-worlds/ answers 200 with a results array',
        'POST /simulate/api/harness-image-worlds/inspect/ with an unsupported runtime answers 400 with error runtime_unsupported and failed_stage detect_runtime',
        'simulate_harness_image_world_inspection exists in Postgres and has 0 rows for the minted image ref',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // 5 UI_READY browser steps (300s) + API/PG checks + 60s headroom.
    test.setTimeout(360_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const mintedImageRef = `ghcr.io/acme/e2e-sim57-${suffix}@sha256:${'a'.repeat(64)}`;
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        organizationId: actor.organizationId,
        workspaceId: actor.workspaceId,
        mintedImageRef,
      }),
    });

    const envListRes = await actor.api.request<{ count?: number }>(
      'get',
      '/simulate/api/harness-environments/',
      { params: { page: 1, page_size: 1 } },
    );
    expect(envListRes.status).toBe(200);
    const hasExistingEnvironments = (envListRes.body?.count ?? 0) > 0;

    await test.step(
      'ui: verify Build catalog (inline when empty, drawer when environments exist) and outlined Open setup',
      async () => {
        await page.goto(ENVIRONMENTS);
        await expect(page).toHaveURL(exactPath(ENVIRONMENTS), { timeout: UI_READY });
        const fromCodeRow = page.getByRole('listitem', { name: 'Build from code' });
        if (hasExistingEnvironments) {
          await page
            .getByRole('button', { name: 'Build environment', exact: true })
            .click();
          await expect(page).toHaveURL(exactPath(`${ENVIRONMENTS}?build=`), {
            timeout: UI_READY,
          });
          await expect(fromCodeRow).toBeVisible({ timeout: UI_READY });
        } else {
          await expect(fromCodeRow).toBeVisible({ timeout: UI_READY });
          await expect(
            page.getByRole('button', { name: 'Build environment', exact: true }),
          ).toHaveCount(0);
          await expect(
            page.getByRole('button', {
              name: 'Build an environment',
              exact: true,
            }),
          ).toHaveCount(0);
        }
        const openSetupBtn = fromCodeRow.getByRole('button', { name: 'Open setup' });
        await expect(openSetupBtn).toBeVisible({ timeout: UI_READY });
        await expect(openSetupBtn).toHaveClass(/MuiButton-outlined/, {
          timeout: UI_READY,
        });
        // Default-on VITE_CONTAINER_IMAGE_WORLDS_ENABLED shows the container-image card.
        const containerImageRow = page.getByRole('listitem', {
          name: 'From your container image',
        });
        await expect(containerImageRow).toBeVisible({ timeout: UI_READY });
        const inspectBtn = containerImageRow.getByRole('button', {
          name: 'Inspect an image',
        });
        await expect(inspectBtn).toBeVisible({ timeout: UI_READY });
        await expect(inspectBtn).toHaveClass(/MuiButton-outlined/, {
          timeout: UI_READY,
        });
      },
      { timeout: UI_READY },
    );

    const modeGroup = page.getByRole('group', { name: 'From code' });

    await test.step(
      'ui: open Build from code and verify CLI setup',
      async () => {
        await page
          .getByRole('listitem', { name: 'Build from code' })
          .getByRole('button', { name: 'Open setup' })
          .click();
        await expect(page).toHaveURL(exactPath(`${ENVIRONMENTS}?build=from-code`), {
          timeout: UI_READY,
        });
        await expect(modeGroup.getByRole('button')).toHaveText(FROM_CODE_MODES, {
          timeout: UI_READY,
        });
        await expect(modeGroup.getByRole('button', { name: 'CLI' })).toHaveAttribute(
          'aria-pressed',
          'true',
          { timeout: UI_READY },
        );
        await expect(page.getByText(CLI_NEEDS, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(CLI_INSTALL_CMD, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(CLI_CREATE_CMD, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        await expect(page.getByText(CLI_RUN_CMD)).toBeVisible({ timeout: UI_READY });
        await expect(page.getByText('brew install future-agi/tap/fi')).toHaveCount(0);
        await expect(page.getByText(/Planned\s+—/)).toHaveCount(0);
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: switch to Python SDK tab and verify futureagi>=0.9.0 snippet',
      async () => {
        const pythonBtn = modeGroup.getByRole('button', { name: 'Python SDK' });
        await pythonBtn.click();
        await expect(pythonBtn).toHaveAttribute('aria-pressed', 'true', {
          timeout: UI_READY,
        });
        await expect(page.getByText(PYTHON_NEEDS, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        const codeBlock = page.locator('pre').first();
        await expect(codeBlock).toBeVisible({ timeout: UI_READY });
        const snippet = await codeBlock.innerText();
        expect(snippet).toContain('from fi import Client');
        expect(snippet).toContain('client.simulation.jobs.upload_sources(');
        expect(snippet).toContain('client.simulation.jobs.create(');
        expect(snippet).toContain('client.simulation.wait_for_job(env_id)');
        expect(snippet).toContain('client.simulation.environments.run(env_id, trials=3)');
        expect(snippet).toContain('client.simulation.wait_for_run(');
        expect(snippet).not.toContain('client.sim.environments');
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: switch to Connect with MCP tab and verify MCP setup and prompt',
      async () => {
        const agentBtn = modeGroup.getByRole('button', { name: 'Connect with MCP' });
        await agentBtn.click();
        await expect(agentBtn).toHaveAttribute('aria-pressed', 'true', {
          timeout: UI_READY,
        });
        await expect(page.getByText(MCP_ADD_CMD, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
        const mcpLink = page.getByRole('link', { name: 'Settings → MCP Server' });
        await expect(mcpLink).toBeVisible({ timeout: UI_READY });
        await expect(mcpLink).toHaveAttribute('href', MCP_SETTINGS_PATH);
        await expect(page.locator('pre').first()).toContainText(CLI_CREATE_CMD, {
          timeout: UI_READY,
        });
      },
      { timeout: UI_READY },
    );

    await test.step(
      'ui: direct ?build=from-code deep-link opens the From code panel',
      async () => {
        await page.goto(`${ENVIRONMENTS}?build=from-code`);
        await expect(page).toHaveURL(exactPath(`${ENVIRONMENTS}?build=from-code`), {
          timeout: UI_READY,
        });
        await expect(page.getByText(CLI_NEEDS, { exact: true })).toBeVisible({
          timeout: UI_READY,
        });
      },
      { timeout: UI_READY },
    );

    // API + Postgres storage lane: default-on HARNESS_CONTAINER_IMAGE_WORLDS_ENABLED surface.
    const listRes = await actor.api.request<{ results?: unknown[] }>(
      'get',
      IMAGE_WORLDS_LIST,
    );
    expect(listRes.status).toBe(200);
    expect(Array.isArray(listRes.body?.results)).toBe(true);

    const inspectRes = await actor.api.request<Record<string, unknown>>(
      'post',
      IMAGE_WORLDS_INSPECT,
      {
        data: {
          image_ref: mintedImageRef,
          runtime: 'oracle_rest',
        },
      },
    );
    expect(inspectRes.status).toBe(400);
    expect(inspectRes.body?.error).toBe('runtime_unsupported');
    expect(inspectRes.body?.failed_stage).toBe('detect_runtime');

    const rows = await probe.pg<{ total: string }>(
      'SELECT count(*)::text AS total FROM simulate_harness_image_world_inspection WHERE organization_id = $1 AND image_ref = $2',
      [actor.organizationId, mintedImageRef],
    );
    expect(rows[0]?.total).toBe('0');
  },
);
