import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.workspaceConfig.*
const PLANS_API = '/workspace-config/plans/';
const STATE_API = '/workspace-config/state/';
// frontend/src/utils/axios.js endpoints.develop.prompt.*
const promptDraftPath = (id: string) => `/model-hub/prompt-templates/${id}/add-new-draft/`;
const promptCommitPath = (id: string) => `/model-hub/prompt-templates/${id}/commit/`;
// frontend/src/routes/paths.js paths.dashboard.settings.developer
const DEVELOPER_PAGE = '/dashboard/settings/developer';
// e2e/README.md: first-paint budget for browser waits.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

interface PlanChange {
  kind: string;
  key: string;
  op: string;
  reversible: boolean;
}

interface ConfigPlanResponse {
  id: string;
  ref: string;
  workspace: { id: string; name: string };
  status: string;
  has_irreversible: boolean;
  changes: PlanChange[];
}

interface WorkspaceStateResponse {
  workspace: { id: string; name: string };
  items: Array<{
    kind: string;
    key: string;
    object_id: string;
    state: 'in_sync' | 'drift' | 'missing';
    last_plan: string | null;
  }>;
}

interface AddDraftResponse {
  status: boolean;
  result: Array<{ id: string; template_version: string }>;
}

test('SET-E2E-007: settings plan applies via deep link, reconciles to no-op, and flags console edits as drift', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SET-E2E-007',
    area: 'settings',
    userGoal: 'Create a prompt settings plan via the API, review and apply it through the Settings → Developer deep link, see In sync and history, verify re-plan produces zero changes, and see Drift after a console prompt edit.',
    steps: [
      'create a pending settings plan adding one unique prompt through POST /workspace-config/plans/',
      'open Settings → Developer with ?plan=<ref> so PlanDrawer opens automatically and apply the plan',
      'verify Settings the file manages shows In sync and Recent changes lists the applied plan',
      'verify Postgres workspace_config_configplan and workspace_config_managedsetting rows and verify re-planning the same file returns zero changes',
      'edit and commit a new default version of the prompt via the console prompt endpoints and verify Settings → Developer shows Drift',
    ],
    backendChecks: [
      'PG workspace_config_configplan records status=applied and workspace_config_managedsetting records the managed prompt with deleted=false',
      'POST /workspace-config/plans/ with the identical document after apply returns zero changes',
      'GET /workspace-config/state/ transitions the managed prompt from in_sync to drift after a new default prompt version is committed',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Multi-step browser + API journey (deep-link apply, PG check, re-plan no-op, console edit, drift reload).
  test.setTimeout(240_000);

  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const promptName = `e2e-sac-${suffix}`;
  const documentPayload = {
    version: 1,
    prompts: {
      [promptName]: {
        description: 'E2E managed support greeting',
        model: 'gpt-4o-mini',
        configuration: { temperature: 0.2, max_tokens: 400 },
        messages: [
          { role: 'system', content: 'You are a concise support agent.' },
          { role: 'user', content: '{{question}}' },
        ],
      },
    },
  };

  const createdPlan = await actor.api.post<ConfigPlanResponse>(PLANS_API, {
    origin: 'file',
    document: documentPayload,
    source_label: 'futureagi.settings.yaml @ e2e1234',
  });
  expect(createdPlan.status).toBe('pending');
  expect(createdPlan.has_irreversible).toBe(false);
  expect(createdPlan.changes).toHaveLength(1);
  expect(createdPlan.changes[0]).toMatchObject({
    kind: 'prompts',
    key: promptName,
    op: 'add',
    reversible: true,
  });

  const workspaceName = createdPlan.workspace.name;

  await testInfo.attach('seeded-settings-as-code-context', {
    contentType: 'application/json',
    body: JSON.stringify({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      workspaceName,
      planId: createdPlan.id,
      planRef: createdPlan.ref,
      promptName,
    }),
  });

  await test.step('UI: open ?plan=<ref> deep link and apply the pending plan', async () => {
    await page.goto(`${DEVELOPER_PAGE}?plan=${encodeURIComponent(createdPlan.ref)}`, {
      waitUntil: 'domcontentloaded',
    });
    await ui(page.getByText(`prompts/${promptName}`, { exact: true }).first()).toBeVisible();
    await ui(page.getByText('+ Add', { exact: true })).toBeVisible();
    await ui(page.getByText('Reversible', { exact: true })).toBeVisible();
    await expect(page.getByText(/I understand one change is irreversible/i)).toHaveCount(0);

    const applyButton = page.getByRole('button', { name: `Apply to ${workspaceName}` });
    await ui(applyButton).toBeEnabled();
    await applyButton.click();

    await ui(page.getByText(`Applied to ${workspaceName}.`, { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Close' }).click();
  });

  await test.step('UI: Settings the file manages shows In sync and Recent changes lists the plan', async () => {
    const managedTable = page.getByRole('table', { name: 'Settings the file manages' });
    await ui(managedTable).toBeVisible();
    const managedRow = managedTable.locator('tbody tr', { hasText: `prompts/${promptName}` });
    await ui(managedRow).toBeVisible();
    await ui(managedRow.getByText('In sync', { exact: true })).toBeVisible();

    const historyTable = page.getByRole('table', { name: 'Recent changes' });
    await ui(historyTable).toBeVisible();
    const historyRow = historyTable.locator('tbody tr', { hasText: createdPlan.ref });
    await ui(historyRow).toBeVisible();
    await ui(historyRow.getByText(`Apply · ${workspaceName}`, { exact: true })).toBeVisible();
    await ui(historyRow.getByRole('button', { name: 'Roll back' })).toBeVisible();
  });

  let managedObjectId = '';

  await test.step('storage & API: PG rows match, state is in_sync, and re-plan returns zero changes', async () => {
    const planRows = await probe.pg<{ status: string }>(
      `SELECT status FROM workspace_config_configplan
        WHERE id = $1 AND workspace_id = $2 AND deleted = false`,
      [createdPlan.id, actor.workspaceId],
    );
    expect(planRows).toEqual([{ status: 'applied' }]);

    const managedRows = await probe.pg<{ key: string; object_id: string }>(
      `SELECT key, object_id::text AS object_id FROM workspace_config_managedsetting
        WHERE workspace_id = $1 AND kind = 'prompts' AND key = $2 AND deleted = false`,
      [actor.workspaceId, promptName],
    );
    expect(managedRows).toHaveLength(1);
    managedObjectId = managedRows[0].object_id;

    const state = await actor.api.get<WorkspaceStateResponse>(STATE_API);
    const stateItem = state.items.find((item) => item.key === promptName);
    expect(stateItem).toMatchObject({
      kind: 'prompts',
      key: promptName,
      object_id: managedObjectId,
      state: 'in_sync',
      last_plan: createdPlan.ref,
    });

    const replan = await actor.api.post<ConfigPlanResponse>(PLANS_API, {
      origin: 'file',
      document: documentPayload,
      source_label: 'futureagi.settings.yaml @ e2e1234',
    });
    expect(replan.changes).toEqual([]);
  });

  await test.step('console edit transitions state to Drift in API and UI', async () => {
    const draft = await actor.api.post<AddDraftResponse>(promptDraftPath(managedObjectId), {
      new_prompts: [
        {
          prompt_config: [
            {
              messages: [
                { role: 'system', content: 'Edited directly in the console.' },
                { role: 'user', content: '{{question}}' },
              ],
              configuration: { model: 'gpt-4o-mini', temperature: 0.7, max_tokens: 400 },
              placeholders: [],
            },
          ],
          variable_names: { question: [] },
          evaluation_configs: [],
          metadata: {},
        },
      ],
    });
    expect(draft.status).toBe(true);
    const nextVersion = draft.result[0].template_version;

    await actor.api.post(promptCommitPath(managedObjectId), {
      version_name: nextVersion,
      message: 'Console edit to verify drift',
      is_draft: false,
      set_default: true,
    });

    const driftedState = await actor.api.get<WorkspaceStateResponse>(STATE_API);
    const driftedItem = driftedState.items.find((item) => item.key === promptName);
    expect(driftedItem?.state).toBe('drift');

    await page.goto(DEVELOPER_PAGE, { waitUntil: 'domcontentloaded' });
    const managedTable = page.getByRole('table', { name: 'Settings the file manages' });
    await ui(managedTable).toBeVisible();
    const managedRow = managedTable.locator('tbody tr', { hasText: `prompts/${promptName}` });
    await ui(managedRow).toBeVisible();
    await ui(managedRow.getByText('Drift', { exact: true })).toBeVisible();
  });
});
