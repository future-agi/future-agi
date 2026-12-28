import { backdateToExistingCustomer } from '../../lib/existing-customer';
import { flowAnnotation } from '../../lib/flow-meta';
import { test, expect } from '../../lib/scope-actors';

// Coverage this flow does not claim, and what covers it instead:
// - The other simulation writes a Viewer is refused: simulate/tests/test_viewer_role_checks.py
//   tries a Viewer write on every labelled route.
// - The Viewer's locks on an environment: SIM-E2E-037.

// One browser action's first-paint budget (see README "UI_READY").
const UI_READY = 60_000;
// futureagi/simulate/urls.py: agent-definitions-create, .../versions/create/ and agent-definitions-edit.
const CREATE = '/simulate/agent-definitions/create/';
const createVersion = (agentId: string) => `/simulate/agent-definitions/${agentId}/versions/create/`;
const edit = (agentId: string) => `/simulate/agent-definitions/${agentId}/edit/`;
// The Viewer labels of those two routes: simulate/views/agent_version.py CreateAgentVersionView.post
// and simulate/views/agent_definition.py EditAgentDefinitionView.put.
const VERSION_ACTION = 'create an agent version';
const EDIT_ACTION = 'edit an agent';
// tfc/permissions/utils.py::viewer_denied_message, with the code from tfc/utils/api_errors.py.
const refusal = (action: string) => ({
  code: 'viewer_read_only', action, detail: `Viewers can't ${action}. Ask a workspace admin for the Member role.`,
});

interface Refusal { code: string; detail: string; action?: string }

// journey: a Viewer needs a second account, which only scopeActors.openContext gives; it opens the page already signed in.
test(
  'AGENT-E2E-031: a Viewer reads an agent definition, finds saving and new versions locked, and is refused both by the API',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'AGENT-E2E-031',
      area: 'agents',
      userGoal:
        "A Viewer of a workspace opens one of its agent definitions and reads its prompt, can't save a change or create a version, and the API refuses both when they try anyway",
      steps: [
        "create a chat agent in the owner's workspace through the API, in an org that predates the Simulate cutoff",
        'as a Viewer of that workspace, open the agent definition',
        'look at Create new version',
        'type another prompt into the form',
        'as the same Viewer, create a version and edit the agent through the API',
      ],
      browserChecks: [
        "the form shows the agent's prompt",
        'Create new version is disabled',
        'Save appears with the typed change and is disabled',
      ],
      backendChecks: [
        `the new version answers 403 with code viewer_read_only, action "${VERSION_ACTION}" and its reason`,
        `the edit answers 403 with code viewer_read_only, action "${EDIT_ACTION}" and its reason`,
        'the agent keeps its one version, its name and its prompt (storage lane, Postgres)',
      ],
    }),
  },
  async ({ browser, scopeActors, scopeProbe }, testInfo) => {
    // Seeding + three UI_READY browser steps + two API calls + headroom.
    test.setTimeout(300_000);
    const owner = scopeActors.ownerA;
    const viewer = scopeActors.viewer;
    await backdateToExistingCustomer(owner.organizationId);
    const name = `e2e-agent31-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const prompt = `Answer billing questions. ${name}`;
    const { agent } = await owner.api.post<{ agent: { id: string } }>(CREATE, {
      agent_name: name,
      agent_type: 'text',
      languages: ['en'],
      inbound: true,
      description: prompt,
      commit_message: 'First prompt',
    });
    await testInfo.attach('created-agent', { contentType: 'application/json', body: JSON.stringify({ agentId: agent.id, name, organizationId: owner.organizationId, workspaceId: owner.workspaceId }) });

    const stored = () => scopeProbe.pg<{ agent_name: string; version_number: number; prompt: string }>(
      `SELECT a.agent_name, v.version_number, v.configuration_snapshot->>'description' AS prompt
         FROM simulate_agent_definition a JOIN simulate_agent_version v ON v.agent_definition_id = a.id
        WHERE a.id = $1 AND a.deleted = false AND v.deleted = false`,
      [agent.id],
    );
    const untouched = [{ agent_name: name, version_number: 1, prompt }];
    expect(await stored()).toEqual(untouched);

    const context = await scopeActors.openContext(browser, viewer);
    const page = await context.newPage();
    const promptField = page.getByLabel(/^Prompt\/Chains/);

    await test.step('ui: the Viewer reads the agent', async () => {
      // journey: the agent definitions list redirects to Connected agents, whose rows open another page.
      await page.goto(`/dashboard/simulate/agent-definitions/${agent.id}`);
      await expect(promptField).toHaveValue(prompt, { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: a new version is locked', async () => {
      await expect(page.getByRole('button', { name: 'Create new version', exact: true })).toBeDisabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('ui: a typed change cannot be saved', async () => {
      await promptField.fill(`${prompt} changed`);
      await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeDisabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    const version = await scopeActors.send<Refusal>(viewer, 'POST', createVersion(agent.id), {
      description: `${prompt} changed`, commit_message: 'Second prompt',
    });
    expect(version.status).toBe(403);
    expect(version.body).toMatchObject(refusal(VERSION_ACTION));

    const edited = await scopeActors.send<Refusal>(viewer, 'PUT', edit(agent.id), { agent_name: `${name} changed` });
    expect(edited.status).toBe(403);
    expect(edited.body).toMatchObject(refusal(EDIT_ACTION));
    expect(await stored()).toEqual(untouched);

    await context.close();
  },
);
