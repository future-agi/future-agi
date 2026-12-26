import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedStoppedFirstBuild } from './first-build-newer-version.seed';

// A first build that stopped (its /health check failed) is pinned to the agent version it started on. Once the fix is
// pushed and v2 passes its check, Make default on v2 now moves the environment's default agent and its build pin
// together, where it used to answer 409 "The environment isn't ready; the default can't be changed now".
//
// Not claimed here: the "Try again on v2" offer on the stopped build's card. It is an environment nudge, and the e2e
// stack leaves HARNESS_VERSIONING_NUDGES_ENABLED off (e2e/stack/docker-compose.e2e.yml), so the card is never raised
// there; futureagi/simulate/tests/test_harness_first_build_offer.py and
// frontend/src/sections/simulate/environments/workspace/__tests__/BuildStoppedStrip.newerVersion.test.jsx cover it.

// Every browser expect's budget: one action's first paint beside other workers.
const UI_READY = 60_000;

// The way to the environment, pinned as flows/simulate/run-eval-input-missing.spec.ts pins it:
// frontend/src/layouts/dashboard/config-navigation.jsx (the sidebar's "Environments" link);
// sections/simulate/environments/components/EnvironmentFilters.jsx (the list's search box).
const NAV_ENVIRONMENT = 'Environments';
const ENV_SEARCH = 'Search by environment or agent name, repository or exact ID';
// workspace/overview/overview.constants.js AGENT_SUMMARY_COPY.more and .manage: the agent's ⋯ menu and its
// "Manage versions" item, which opens the agent versions drawer (workspace/agents/AgentVersionsPanel.jsx).
const MORE_AGENT_ACTIONS = 'More agent actions';
const MANAGE_VERSIONS = 'Manage versions';
// workspace/workspace.constants.js VERSIONS_COPY.makeDefault: the row's button is labelled "Make <label> the default"
// and the confirm dialog's button reads "Make default" (workspace/versions/MakeDefaultConfirm.jsx).
// workspace/agents/agentVersionStatus.js named(): the label, then " · <name>" when the version has one.
const makeDefaultFor = (label: string) => new RegExp(`^Make ${label}( · .+)? the default$`);
const CONFIRM = 'Make default';
// frontend/src/api/simulate-environments/versions.js moveDefault: POST
// /simulate/api/harness-environments/{id}/versions/{piece}/{version_id}/default/ (views/harness_environment.py
// move_default).
const moveDefaultPath = (env: string, version: string) =>
  `/simulate/api/harness-environments/${env}/versions/agent/${version}/default/`;
// futureagi/simulate/services/hosted_harness.py BUILD_PIN_KEY, and
// futureagi/simulate/services/harness_versioning/first_build.py BASE_KEY.
const BUILD_PIN_KEY = 'build_agent_version_id';
const BASE_KEY = 'first_build_base_agent_version_id';

interface JobRow { state: string; agent_version_id: string; pin: string | null; base: string | null; env_version: string | null }

const postOf = (path: string) => (response: Response) =>
  response.request().method() === 'POST' && new URL(response.url()).pathname.endsWith(path);

test(
  'SIM-E2E-101: a person makes a passed newer agent version the default of a first build that stopped, and the build follows it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-101',
      area: 'simulate',
      userGoal:
        'A person whose first build stopped on v1 opens the environment after the fixed v2 passed its check and makes v2 the default agent: the move is accepted, and the stopped build is now pinned to v2, so trying it again builds the fix. Not claimed: the Try again on v2 card (nudges are off on this stack; backend and frontend unit tests cover it).',
      steps: [
        'seed a built environment with a saved agent version (lib/environment-seed.ts, agentVersion), then make it a stopped first build pinned to v1 and save v2 with its check passed (first-build-newer-version.seed.ts)',
        'read the job row from Postgres',
        'sign in through the sign-in page',
        'reach the environment by clicks: Environments in the sidebar and a search for the displayed agent name',
        'open More agent actions, then Manage versions',
        'press Make default on v2 and confirm',
      ],
      backendChecks: [
        'before: simulate_hosted_harness_job is failed with no environment version, its default agent and build pin both v1',
        'the page\'s POST …/versions/agent/{v2}/default/ answers 200, not 409',
        'after: the same row has default agent v2, build pin v2 and first_build_base_agent_version_id v1, and is still failed with no environment version',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Each browser step carries its own budget: sign-in 2 × UI_READY, the list and search 2 × UI_READY, the menu,
    // the drawer row and the confirm 3 × UI_READY, the response UI_READY = 480 s, plus 60 s for the seeds and the
    // Postgres reads, which carry no budget of their own.
    test.setTimeout(540_000);
    const name = `e2e-first-build-${testInfo.workerIndex}-${Date.now().toString(36)}`;

    const agentName = `support-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name,
      agentName,
      agentVersion: true,
    });
    const stopped = seedStoppedFirstBuild({
      organizationId: actor.organizationId,
      environmentId: environment.environmentId,
    });
    const label = `v${stopped.v2Number}`;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, organizationId: actor.organizationId, environmentId: environment.environmentId, ...stopped,
    }) });

    const readJob = async () => {
      const [row] = await probe.pg<JobRow>(
        `SELECT state, agent_version_id::text AS agent_version_id,
                payload -> 'metadata' ->> $2 AS pin, payload -> 'metadata' ->> $3 AS base,
                environment_version_id::text AS env_version
           FROM simulate_hosted_harness_job WHERE id = $1`,
        [environment.environmentId, BUILD_PIN_KEY, BASE_KEY]);
      return row;
    };

    // Check 1 (step 2).
    const before = await readJob();
    await testInfo.attach('job-before', { contentType: 'application/json', body: JSON.stringify(before) });
    expect(before).toEqual({ state: 'failed', agent_version_id: stopped.v1, pin: stopped.v1, base: null, env_version: null });

    await test.step('sign in through the sign-in page', async () => {
      await signInThroughPage(page, actor, { timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\//, { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the environment', async () => {
      await page.getByRole('link', { name: NAV_ENVIRONMENT, exact: true }).click({ timeout: UI_READY });
      await expect(page).toHaveURL(/\/dashboard\/simulate\/environments\b/, { timeout: UI_READY });
      const searched = page.waitForResponse((response) => {
        const url = new URL(response.url());
        return url.pathname.endsWith('/simulate/api/harness-environments/') &&
          url.searchParams.get('search') === agentName;
      }, { timeout: UI_READY });
      await page.getByPlaceholder(ENV_SEARCH).fill(agentName, { timeout: UI_READY });
      const response = await searched;
      expect(response.status()).toBe(200);
      expect((await response.json()).results).toContainEqual(expect.objectContaining({
        id: environment.environmentId, name, agent: expect.objectContaining({ name: agentName }),
      }));
      await expect(page.getByRole('row').filter({ hasText: name })).toContainText(agentName, { timeout: UI_READY });
      await page.getByRole('row').filter({ hasText: name }).getByText(name, { exact: true })
        .click({ timeout: UI_READY });
      await expect(page).toHaveURL(new RegExp(`/environments/${environment.environmentId}\\b`), { timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    await test.step('open the agent versions', async () => {
      await page.getByRole('button', { name: MORE_AGENT_ACTIONS }).click({ timeout: UI_READY });
      await page.getByRole('menuitem', { name: MANAGE_VERSIONS }).click({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    const moved = page.waitForResponse(postOf(moveDefaultPath(environment.environmentId, stopped.v2)),
      { timeout: UI_READY });
    await test.step('make v2 the default and confirm', async () => {
      await page.getByRole('button', { name: makeDefaultFor(label) }).click({ timeout: UI_READY });
      await page.getByRole('dialog').getByRole('button', { name: CONFIRM, exact: true }).click({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    // Check 2.
    const response = await moved;
    const raw = await response.text();
    await testInfo.attach('move-default', { contentType: 'application/json', body: JSON.stringify({
      status: response.status(), body: raw,
    }) });
    expect(response.status()).toBe(200);

    // Check 3.
    const after = await readJob();
    await testInfo.attach('job-after', { contentType: 'application/json', body: JSON.stringify(after) });
    expect(after).toEqual({ state: 'failed', agent_version_id: stopped.v2, pin: stopped.v2, base: stopped.v1, env_version: null });
  },
);
