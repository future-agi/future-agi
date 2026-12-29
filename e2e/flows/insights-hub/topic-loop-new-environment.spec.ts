import { test, expect, signInThroughPage } from '../../lib/fresh-licensed-page-sign-in';
import { AGENT_SOURCE_DIR } from '../../lib/agent-source';
import { finishStoppedBuild } from '../../lib/environment-seed';
import { flowAnnotation } from '../../lib/flow-meta';
import { redactionSafeSuffix } from '../../lib/redaction-safe-suffix';
import { POLL, type StateProbe } from '../../lib/state-probe';
import { topicPath } from './hub-seed';
import { importsOf, sendCases } from './loop-environment';
import { drawer, expectCard, idsOf, NOTHING_DONE, openTopic, rowOf, seedLoopProject, stopLoop, tile, ui, UI_READY,
  WENT_WRONG, type LoopProject } from './loop-steps';

// What this stack can do of a build, and what stands in for the rest:
// - connecting the agent is real but for the model that reads its code (mock-daytona, as AGENT-E2E-018);
// - the build is asked for from the page and stops at once: no sandbox starts here
//   (sandbox_launch_failed). That is a state people meet, and the topic's step has words for it;
// - the builder that would have finished it is a stand-in, run outside the browser on that same build
//   (lib/environment-seed.ts finishStoppedBuild). What the page then says and does is the product's.
// The organization is the test's own: the flow starts where no agent is connected yet.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. connect the agent on a page that names no project: the banner asks for the link.
// 2. have the build test something else: the job lacks the topic.
// 3. skip the stand-in: the banner goes on saying that the build stopped.
// 4. expect a session that went right among the cases.
// And with the server broken: an agent connected without its project (services/production_project.py), an import
// saved without its topic (views/harness_environment.py _selection_with_topic), a build that drops what it
// should test (services/harness_provider.py test_focus).

const CASES = WENT_WRONG.length;
// e2e/stack/mock-daytona/server.mjs SCAN: the one agent every scan finds.
const FOUND_AGENT = 'support_agent';
// frontend/src/sections/agent-playground/connect/ConnectAgentSteps.jsx AgentDetails: the Name field's label
// is not linked to its input, so its placeholder is the only stable handle (as AGENT-E2E-018).
const NAME_PLACEHOLDER = 'Support agent';
const AGENT_PAGE = /^\/dashboard\/agents\/connected\/([0-9a-f-]{36})\/overview$/;
const ENVIRONMENT_PAGE = /^\/dashboard\/simulate\/environments\/([0-9a-f-]{36})$/;

let started: LoopProject | undefined;
test.afterEach(async ({ actor, probe }) => {
  if (!started) return;
  const { projectId } = started;
  started = undefined;
  await stopLoop(actor, probe, projectId);
});

/** Every environment of the organization, built or not; a run of one names it in environment_id. */
const environmentsOf = (probe: StateProbe, organizationId: string) =>
  probe.pg<{ id: string; state: string; failure: string | null; name: string; agent: string; focus: string | null }>(
    `SELECT id::text AS id, state, failure->>'code' AS failure, payload->'metadata'->>'name' AS name,
            payload->'metadata'->>'agent_definition_id' AS agent, payload->'metadata'->>'test_focus' AS focus
       FROM simulate_hosted_harness_job WHERE organization_id = $1 AND environment_id IS NULL AND deleted = false`,
    [organizationId]);

test.use({ viewport: { width: 1600, height: 1100 } });

test('INSIGHTSHUB-E2E-028: get to a new environment from a topic, connecting the agent on the way', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-028', area: 'insights-hub',
    userGoal: 'From the page of a topic that goes wrong, with no agent connected yet, connect the agent that has these sessions, build its environment for this topic, and put the topic\'s failed sessions into it, without losing my way back',
    steps: [
      'send 9 sessions to a new Observe project of a new organization and sort them: 6 into one topic, 2 into another, 1 into none',
      'sign in, open Insights from the sidebar, choose the project and click the topic',
      'click Build tests, choose Environment and Connect the agent',
      'upload the agent\'s folder, pick the agent found, name it, run preflight and connect it',
      'go straight back to the topic by the banner, and click Build environment in the step that is open',
      'confirm what was read of the agent, name the environment and build it',
      'go back to the topic, read that the build stopped, and open the environment from the step',
      'once the builder\'s stand-in has finished the build, reload it and click Add them in the banner',
      'add the cases to the environment, create the drafts and go back to the topic',
    ],
    backendChecks: [
      'Postgres holds one agent in the organization, whose production project is the topic\'s project',
      'Postgres holds one environment build, of that agent, asked to test this topic by name; the stack\'s sandbox refused its launch',
      'Postgres holds one import in that same environment, kept with this topic, whose cases are exactly its 3 sessions that went wrong',
    ],
    browserChecks: [
      'the step first says that no agent is connected, and after connecting one names it without a reload',
      'the build opens with the topic as what it should test',
      'the tile and the step say that the build stopped, and the banner that it is ready once it is',
      'the tile says 3 being drafted, also after a reload',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.skip(process.env.E2E_STACK === 'standalone',
    'agent reading runs on worker-reading and mock-daytona in the distributed E2E stack');
  // 2 SPAN_VISIBLE 30 + 2 ASYNC_JOB 120 + the seeds 90 + sign-in 2 UI_READY 120 + the eleven steps in the page
  // 660 = 1,020 s.
  test.setTimeout(1_020_000);
  page.setDefaultTimeout(UI_READY);
  // The sessions' text goes through redaction on its way into the environment.
  const suffix = redactionSafeSuffix(testInfo.workerIndex);
  const agentName = `e2e-hub28-agent-${suffix}`;
  const environmentName = `e2e-hub28-env-${suffix}`;
  const loop = await test.step('seed: 9 sessions, sorted into topics', () =>
    seedLoopProject(actor, probe, testInfo, 'hub28', suffix));
  started = loop;
  const atTopic = (url: URL) => url.pathname === topicPath(loop.projectId, 'want', loop.topicId);
  const step = drawer(page, 'Build tests');
  const banner = page.getByTestId('return-to-topic-banner');

  await test.step('UI: sign in and open the topic', async () => {
    await signInThroughPage(page, actor);
    await openTopic(page, loop);
    await expectCard(page, NOTHING_DONE, 0);
  }, { timeout: 3 * UI_READY });

  await test.step('UI: the step says that no agent is connected, and leads to connecting one', async () => {
    await tile(page, 'Build tests').click();
    await step.getByRole('radio', { name: /^Environment/ }).check();
    await ui(step.getByText(/^An environment runs your agent, and no agent is connected here yet\./)).toBeVisible();
    await step.getByRole('button', { name: 'Connect the agent', exact: true }).click();
    await ui(page).toHaveURL((url) => url.pathname === '/dashboard/agents/connect');
    await ui(banner).toContainText(`Once your agent is connected, go back to “${loop.topicName}” to build its environment.`);
  }, { timeout: UI_READY });

  await test.step('UI: upload the agent\'s folder and connect it', async () => {
    await page.locator('input[type="file"][webkitdirectory]').setInputFiles(AGENT_SOURCE_DIR);
    await expect(page.getByText('We found 1 agent')).toBeVisible({ timeout: UI_READY + POLL.ASYNC_JOB.timeout });
    await page.getByTestId(`found-agent-${FOUND_AGENT}`).getByRole('radio').check();
    await page.getByRole('button', { name: 'Continue', exact: true }).click();
    await page.getByPlaceholder(NAME_PLACEHOLDER, { exact: true }).fill(agentName);
    await page.getByRole('button', { name: 'Run preflight', exact: true }).click();
    const connect = page.getByRole('button', { name: 'Connect agent', exact: true });
    await ui(connect).toBeEnabled();
    await connect.click();
    await ui(page).toHaveURL((url) => AGENT_PAGE.test(url.pathname));
    await ui(banner).toContainText(`Your agent is connected. Go back to “${loop.topicName}” to build its environment.`);
  }, { timeout: 3 * UI_READY + POLL.ASYNC_JOB.timeout });
  const agentId = AGENT_PAGE.exec(new URL(page.url()).pathname)![1];
  await test.step('PG: the agent is linked to the topic\'s project', async () => {
    expect(await probe.pg(
      `SELECT id::text AS id, agent_name, production_project_id::text AS project_id FROM simulate_agent_definition
        WHERE organization_id = $1 AND deleted = false`, [actor.organizationId]))
      .toEqual([{ id: agentId, agent_name: agentName, project_id: loop.projectId }]);
  });

  const focus = `Requests about “${loop.topicName}”, above all those it leaves unresolved.`;
  await test.step('UI: back on the topic the step is open and names the agent at once', async () => {
    await banner.getByRole('button', { name: 'Back to topic', exact: true }).click();
    await ui(page).toHaveURL(atTopic);
    await ui(step.getByRole('radio', { name: /^Environment/ })).toBeChecked();
    await ui(rowOf(step, 'Agent')).toHaveText(agentName);
    await ui(rowOf(step, 'Tests')).toHaveText(focus);
  }, { timeout: UI_READY });

  await test.step('UI: build its environment, for this topic', async () => {
    await step.getByRole('button', { name: 'Build environment', exact: true }).click();
    const build = page.getByRole('dialog', { name: `Build an environment for ${agentName}`, exact: true });
    await ui(build.getByLabel('What should this environment test?', { exact: true })).toHaveValue(focus);
    await build.getByTestId('build-env-name').fill(environmentName);
    // What the reading found of the agent is confirmed by a person before anything is built on it.
    await build.getByRole('button', { name: 'Looks right', exact: true }).click();
    const submit = build.getByRole('button', { name: 'Build environment', exact: true });
    await ui(submit).toBeEnabled();
    await submit.click();
    await ui(page).toHaveURL((url) => ENVIRONMENT_PAGE.test(url.pathname));
  }, { timeout: 2 * UI_READY });
  const environmentId = ENVIRONMENT_PAGE.exec(new URL(page.url()).pathname)![1];
  await testInfo.attach('built', { contentType: 'application/json', body: JSON.stringify({ agentId, environmentId }) });
  await test.step('PG: one build, of that agent, asked to test this topic', async () => {
    await expect.poll(async () => (await environmentsOf(probe, actor.organizationId)).map((one) => one.state),
      POLL.ASYNC_JOB).toEqual(['failed']);
    expect(await environmentsOf(probe, actor.organizationId)).toEqual([{ id: environmentId, state: 'failed',
      failure: 'sandbox_launch_failed', name: environmentName, agent: agentId, focus }]);
  });

  await test.step('UI: the topic says that the build stopped, and leads to it', async () => {
    await ui(banner).toContainText(`The build for “${loop.topicName}” stopped, so it takes no sessions.`);
    await banner.getByRole('button', { name: 'Back to topic', exact: true }).click();
    await ui(page).toHaveURL(atTopic);
    await expectCard(page, { ...NOTHING_DONE, 'Build tests': '2Build testsEnvironment build stopped' }, 0);
    await tile(page, 'Build tests').click();
    await ui(step.getByRole('alert')).toHaveText(
      `The build of “${environmentName}” stopped, so it takes no sessions yet.`);
    await step.getByRole('button', { name: 'Open environment', exact: true }).click();
    await ui(page).toHaveURL((url) => url.pathname === `/dashboard/simulate/environments/${environmentId}`);
  }, { timeout: 2 * UI_READY });

  await test.step('UI: once it is built, the banner leads to the step that adds the cases', async () => {
    const built = finishStoppedBuild({ organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentId });
    await testInfo.attach('finished', { contentType: 'application/json', body: JSON.stringify(built) });
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(banner).toContainText(`Ready for the sessions of “${loop.topicName}”`);
    await banner.getByRole('button', { name: 'Add them', exact: true }).click();
    await ui(page).toHaveURL(atTopic);
    await ui(rowOf(step, 'Cases')).toHaveText(`${CASES} that went wrong`);
    await ui(rowOf(step, 'Goes to')).toHaveText(environmentName);
    await ui(rowOf(step, 'Runs')).toHaveText(agentName);
    await step.getByRole('button', { name: 'Add to environment', exact: true }).click();
  }, { timeout: 3 * UI_READY });
  await test.step('UI: the environment takes them, and the banner leads back', () =>
    sendCases(page, loop, environmentId, CASES), { timeout: 4 * UI_READY });

  await test.step('PG: the import holds the topic\'s sessions that went wrong, and no other', async () => {
    const imports = await importsOf(probe, loop.projectId);
    await testInfo.attach('imports', { contentType: 'application/json', body: JSON.stringify(imports) });
    expect(imports).toEqual([{ id: expect.any(String), environment_id: environmentId, topic_id: loop.topicId,
      source_kind: 'session', cases: idsOf(loop, WENT_WRONG).map((id) => `${id} queued`) }]);
  });
  await test.step('UI: the tile says so, also after a reload', async () => {
    const drafting = { ...NOTHING_DONE, 'Build tests': `2Build tests${CASES} being drafted` };
    await expectCard(page, drafting, 0);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await ui(page).toHaveURL(atTopic);
    await expectCard(page, drafting, 0);
    await testInfo.attach('drafting', { body: await page.screenshot({ fullPage: true }), contentType: 'image/png' });
  }, { timeout: UI_READY });
});
