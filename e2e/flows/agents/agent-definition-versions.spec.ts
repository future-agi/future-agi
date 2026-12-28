import { backdateToExistingCustomer } from '../../lib/existing-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { test as signInTest, expect, signInThroughPage } from '../../lib/page-sign-in';
import { exactPath } from '../../lib/url';

// An org dated before the Simulate cutoff: a newer one has no agent definition pages
// (frontend/src/routes/sections/dashboard.jsx, restrictSimulateToEnvironments).
const test = signInTest.extend({
  actor: [async ({ actor }, use) => {
    await backdateToExistingCustomer(actor.organizationId);
    await use(actor);
  }, { scope: 'worker' }],
});

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// frontend/src/routes/paths.js, dashboard.simulate.
const DEFINITIONS = '/dashboard/simulate/agent-definitions';
const SCENARIOS = '/dashboard/simulate/scenarios';
// futureagi/simulate/urls.py: agent-definitions-create, .../versions/, .../versions/create/ and .../versions/<version_id>/.
const CREATE = '/simulate/agent-definitions/create/';
const versionsPath = (agentId: string) => `/simulate/agent-definitions/${agentId}/versions/`;
// The create form's labels: frontend/src/sections/agents/CreateNewAgent (AgentBasicInfoStep, AgentConfigurationStep,
// AgentBehaviourStep). The saved agent's form (AgentConfiguration/EditAgentDetails.jsx) spells the prompt without spaces.
const NEW_PROMPT = /^Prompt \/ Chains/;
const SAVED_PROMPT = /^Prompt\/Chains/;
const COMMIT = /^Commit Message/;
// frontend/src/sections/agents/CreateAgentScenarioHelp.jsx: opens four seconds after a new agent's page does.
const SCENARIO_HELP = /^Create agent scenarios/;

interface VersionRow { id: string; version_number: number; prompt: string }
interface VersionList { results: { id: string; version_number: number }[] }
interface VersionDetail { configuration_snapshot: { description: string } }

test('AGENT-E2E-030: a version picked on an agent definition is still open after leaving the page and coming back', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'AGENT-E2E-030',
    area: 'agents',
    userGoal:
      'An existing customer creates an agent definition, saves a second version of its prompt, looks at the first version, and finds that same version again after visiting another page or opening its link',
    steps: [
      'sign in as an owner whose org predates the Simulate cutoff',
      'create a chat agent through the three steps of the create form',
      'change the prompt and save, which makes version 2',
      'pick version 1 in the version list',
      'open Scenarios from the sidebar and press Back in the browser',
      'pick version 2, then open the link of version 1',
    ],
    browserChecks: [
      "saving opens version 2 and puts its id in the page's address",
      "after Back the form shows version 1's prompt, version 1 is the one picked in the list, and the address still names it",
      "version 1's link opens version 1 although version 2 is the latest",
    ],
    backendChecks: [
      'simulate_agent_version holds exactly two versions of the agent, each with its own prompt (storage lane, Postgres)',
      'GET /simulate/agent-definitions/{id}/versions/ lists the same two, newest first (API lane)',
      "GET /simulate/agent-definitions/{id}/versions/{version}/ still answers version 1's own prompt (API lane)",
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Sign-in, three form steps, the help popup, save, pick, leave, Back, pick again and the link, one UI_READY each.
  test.setTimeout(11 * UI_READY);
  const token = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const name = `e2e-agent30-${token}`;
  const firstPrompt = `Answer billing questions. ${token}-first`;
  const secondPrompt = `Answer billing and refund questions. ${token}-second`;

  await test.step('ui: sign in', async () => {
    await signInThroughPage(page, actor);
  }, { timeout: UI_READY });

  await test.step('ui: describe a chat agent', async () => {
    // journey: the agent definitions list redirects to Connected agents, so no page links to this form.
    await page.goto(`${DEFINITIONS}/create-new-agent-definition`);
    await page.getByLabel(/^Agent type/).click({ timeout: UI_READY });
    await page.getByRole('menuitem', { name: 'Chat', exact: true }).click();
    await page.getByLabel(/^Agent name/).fill(name);
    await page.getByRole('button', { name: 'Next', exact: true }).click();
  }, { timeout: UI_READY });

  await test.step('ui: keep the default configuration', async () => {
    // The step tracker says "Configuration"; only the open step is headed "Agent Configuration".
    await expect(page.getByText('Agent Configuration', { exact: true })).toBeVisible({ timeout: UI_READY });
    await page.getByRole('button', { name: 'Next', exact: true }).click();
  }, { timeout: UI_READY });

  const agentId = await test.step('ui: give it a prompt and create it', async () => {
    await page.getByLabel(NEW_PROMPT).fill(firstPrompt, { timeout: UI_READY });
    await page.getByLabel(COMMIT).fill('First prompt');
    const [created] = await Promise.all([
      page.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith(CREATE), { timeout: UI_READY },
      ),
      page.getByRole('button', { name: 'Create agent definition', exact: true }).click(),
    ]);
    expect(created.status()).toBe(201);
    const { agent }: { agent: { id: string } } = await created.json();
    await expect(page).toHaveURL(exactPath(`${DEFINITIONS}/${agent.id}`), { timeout: UI_READY });
    return agent.id;
  }, { timeout: UI_READY });
  await testInfo.attach('created-agent', { contentType: 'application/json', body: JSON.stringify({ agentId, name, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });

  const prompt = page.getByLabel(SAVED_PROMPT);
  const version = (number: number) => page.getByRole('radio', { name: new RegExp(`^Version v${number}\\b`) });
  const agentUrl = (versionId: string) => `${DEFINITIONS}/${agentId}?version=${versionId}`;

  await test.step('ui: close the popup a new agent opens with', async () => {
    const help = page.getByRole('dialog', { name: SCENARIO_HELP });
    await expect(help).toBeVisible({ timeout: UI_READY });
    await help.getByRole('button', { name: 'Close', exact: true }).click();
    await expect(help).toBeHidden({ timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: save a second version of the prompt', async () => {
    await expect(prompt).toHaveValue(firstPrompt, { timeout: UI_READY });
    await prompt.fill(secondPrompt);
    await page.getByLabel(COMMIT).fill('Second prompt');
    const [saved] = await Promise.all([
      page.waitForResponse(
        (r) => r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith(`${versionsPath(agentId)}create/`),
        { timeout: UI_READY },
      ),
      page.getByRole('button', { name: 'Save', exact: true }).click(),
    ]);
    expect(saved.status()).toBe(201);
    await expect(version(2)).toBeChecked({ timeout: UI_READY });
  }, { timeout: UI_READY });

  const [first, second] = await test.step('postgres and api: the agent has exactly these two versions', async () => {
    const rows = await probe.pg<VersionRow>(
      `SELECT id, version_number, configuration_snapshot->>'description' AS prompt
         FROM simulate_agent_version WHERE agent_definition_id = $1 AND deleted = false ORDER BY version_number`,
      [agentId],
    );
    expect(rows.map(({ version_number, prompt: stored }) => ({ version_number, prompt: stored }))).toEqual([
      { version_number: 1, prompt: firstPrompt },
      { version_number: 2, prompt: secondPrompt },
    ]);
    const listed = await actor.api.get<VersionList>(versionsPath(agentId));
    expect(listed.results.map(({ id }) => id)).toEqual([rows[1].id, rows[0].id]);
    const kept = await actor.api.get<VersionDetail>(`${versionsPath(agentId)}${rows[0].id}/`);
    expect(kept.configuration_snapshot.description).toBe(firstPrompt);
    return rows;
  });
  await expect(page).toHaveURL(exactPath(agentUrl(second.id)), { timeout: UI_READY });

  // The prompt in the form is the proof: the list and the address alone could name a version the page does not show.
  const showsFirstVersion = async () => {
    await expect(prompt).toHaveValue(firstPrompt, { timeout: UI_READY });
    await expect(page).toHaveURL(exactPath(agentUrl(first.id)), { timeout: UI_READY });
    await expect(version(1)).toBeChecked({ timeout: UI_READY });
  };

  const firstVersionLink = await test.step('ui: pick version 1 and copy its address', async () => {
    await version(1).click({ timeout: UI_READY });
    await showsFirstVersion();
    return page.url();
  }, { timeout: UI_READY });

  await test.step('ui: go to Scenarios from the sidebar', async () => {
    await page.locator('nav a[href^="/dashboard/simulate/"]').filter({ hasText: 'Scenarios' }).click({ timeout: UI_READY });
    await expect(page).toHaveURL(exactPath(SCENARIOS), { timeout: UI_READY });
    await expect(prompt).toHaveCount(0, { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('ui: Back returns to version 1', async () => {
    await page.goBack();
    await showsFirstVersion();
  }, { timeout: UI_READY });

  await test.step('ui: pick version 2, the latest', async () => {
    await version(2).click({ timeout: UI_READY });
    await expect(prompt).toHaveValue(secondPrompt, { timeout: UI_READY });
    await expect(page).toHaveURL(exactPath(agentUrl(second.id)), { timeout: UI_READY });
  }, { timeout: UI_READY });

  // Guards the link itself. It opened the right version before the page kept one across Back, so it proves nothing about that.
  await test.step('ui: the link of version 1 opens version 1', async () => {
    // journey: a version's address is what a teammate shares; this one was copied from the address bar above.
    await page.goto(firstVersionLink);
    await showsFirstVersion();
  }, { timeout: UI_READY });
});
