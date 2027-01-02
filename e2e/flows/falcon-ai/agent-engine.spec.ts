import type { Page } from '@playwright/test';
import { setAgentEngine, watchFalconSocket, type AgentEngine } from '../../lib/agent-engine';
import { columnId, readDataset, seedDataset } from '../../lib/dataset-seed';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';
import { expect, signInThroughPage, test } from '../../lib/fresh-licensed-page-sign-in';
import { clearChatScript, scriptedCalls, setChatScript } from '../../lib/mock-replies';
import { POLL } from '../../lib/state-probe';

// Falcon is an app of licensed installs. The stack installs it without a licence when it
// was started with E2E_FALCON=1 (stack/backend/settings_e2e.py), which no CI profile does
// yet. Everywhere else its pages answer 402 and there is no chat to test.
test.skip(process.env.E2E_FALCON !== '1', 'Needs a stack with the Falcon app: E2E_FALCON=1');
test.skip(process.env.E2E_STACK === 'standalone', 'Falcon chat reaches the mock model on the Distributed stack only');

// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
const MODEL = 'gpt-4o-mini';
// The worker reaches the gateway over the compose network (as flows/evals/eval-task.spec.ts).
const GATEWAY = 'http://agentcc-gateway:8080/v1';
// python_v2 needs nothing beside the backend. With an image that holds the Omega engine
// (docs/omega-engine.md): E2E_AGENT_ENGINES=python,python_v2,omega.
const ENGINES = (process.env.E2E_AGENT_ENGINES ?? 'python_v2').split(',') as AgentEngine[];

// Falcon's question as text, and as a card with buttons. The card says it a second time in a
// hidden line for screen readers, together with the change; hence the end of the line.
const QUESTION = /^(Confirmation required before running|Should Falcon do th[^?]*\?$)/;
const messageBox = (page: Page) => page.getByPlaceholder(/^Ask (anything|a follow-up)\.\.\.$/);

async function say(page: Page, text: string): Promise<void> {
  await messageBox(page).fill(text);
  await page.getByTitle('Send', { exact: true }).click();
}

/** The reply is complete: the Send button is back in the place of Stop. */
async function settled(page: Page): Promise<void> {
  await expect(page.getByTitle('Stop', { exact: true })).toHaveCount(0, { timeout: UI_READY });
  await expect(page.getByTitle('Send', { exact: true })).toBeVisible({ timeout: UI_READY });
}

// One flow; the loop only repeats it on the engines a local run names.
for (const engine of ENGINES) {
  test(`FALCON-E2E-001: a chat asks before it deletes, stops when told, and an agent eval grades a row${ENGINES.length > 1 ? ` (${engine})` : ''}`, {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'FALCON-E2E-001',
      area: 'falcon-ai',
      userGoal: 'A person works with Falcon on an organization that runs on the v2 loop, and an agent eval of the same organization grades a dataset row',
      steps: [
        'sign in through the page and open Chat from the sidebar',
        'ask a question that needs two tools and read the answer',
        'ask Falcon to delete a dataset, read its question and answer yes',
        'stop a long reply in the middle and send the next message',
        'run an agent eval on a dataset row and see its result in the grid',
      ],
      backendChecks: [
        'the model gets the results of both tools before it answers',
        'the dataset is still there while Falcon asks, and deleted after the yes',
        'Stop closes the request to the model',
        'Postgres falcon_ai_message.run_info of the replies names the engine, and none was taken over',
        'the graded cell stores the verdict of the judge and the engine and profile that made it',
      ],
    }),
  }, async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(420_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const scenario = `falcon-engine-${suffix}`;
    const mark = (what: string) => `[e2e-${what}-${suffix}]`;
    setAgentEngine(actor.organizationId, engine);

    const seed = (name: string, answer: string) => seedDataset(actor, { name: `${name}-${suffix}`,
      columns: [{ name: 'question', type: 'text' }, { name: 'answer', type: 'text' }],
      rows: [{ question: `Where is my refund? ${mark('row')}`, answer }] });
    const old = await seed('e2e-old', 'It is on its way.');
    const graded = await seed('e2e-graded', 'We are open on Sunday.');

    const look = { name: 'list_datasets', arguments: {} };
    const drop = { name: 'delete_datasets', arguments: { dataset_ids: [old.datasetId] } };
    const words = Array.from({ length: 80 }, (_, n) => `word${n + 1}`).join(' ');
    setChatScript(scenario, [
      { chat: mark('tools'), title: 'Datasets', turns: [
        { calls: [look, { name: 'list_projects', arguments: {} }] }, { text: `Two datasets, no project. ${mark('answer')}` }] },
      { chat: mark('delete'), turns: [{ calls: [look] }, { text: 'I found it.', calls: [drop] }] },
      { chat: mark('delete'), user: 'yes', turns: [{ calls: [drop] }, { text: `It is gone. ${mark('gone')}` }] },
      { chat: mark('stop'), turns: [{ text: words, delay: 300 }] },
      { chat: mark('stop'), user: 'And now', turns: [{ text: `A short answer. ${mark('next')}` }] },
      { chat: mark('row'), turns: [{ text: JSON.stringify({ explanation: 'The answer is about the opening hours.', result: 'Fail' }) }] },
    ]);
    const lastReply = async () => (await probe.pg<{ content: string; run_info: Record<string, unknown> | null }>(
      `SELECT m.content, m.run_info FROM falcon_ai_message m JOIN falcon_ai_conversation c ON c.id = m.conversation_id
        WHERE c.organization_id = $1 AND m.role = 'assistant' ORDER BY m.created_at DESC LIMIT 1`, [actor.organizationId]))[0];
    const expectEngine = async () => {
      const { run_info: run } = await lastReply();
      // The old loop keeps no record.
      if (engine === 'python') expect(run).toBeNull();
      else expect(run).toMatchObject({ engine, profile: 'v2', reason: 'setting', takeover: null });
    };
    const datasets = () => probe.pg<{ name: string }>(
      'SELECT name FROM model_hub_dataset WHERE organization_id = $1 AND deleted = false ORDER BY name', [actor.organizationId]);

    try {
      await test.step('sign in and open Chat', async () => {
        const socketOpen = await watchFalconSocket(page);
        await signInThroughPage(page, actor, { timeout: UI_READY });
        await page.getByRole('navigation').getByRole('link', { name: 'Chat', exact: true }).click({ timeout: UI_READY });
        await expect(messageBox(page)).toBeVisible({ timeout: UI_READY });
        await socketOpen(UI_READY);
      });

      await test.step('a question that needs two tools', async () => {
        await say(page, `Which datasets and projects do I have? ${mark('tools')}`);
        await expect(page.getByText(mark('answer'))).toBeVisible({ timeout: UI_READY });
        await settled(page);
        await expect(page.getByRole('button', { name: /^2 steps/ })).toBeVisible();
        const [asked] = scriptedCalls(scenario).filter((call) => call.turn === 1);
        const results = asked.body.messages.filter((message) => message.role === 'tool');
        expect(results).toHaveLength(2);
        expect(JSON.stringify(results)).toContain(`e2e-graded-${suffix}`);
        await expectEngine();
      });

      await test.step('a delete waits for a yes', async () => {
        await say(page, `Look at my datasets and delete e2e-old-${suffix} ${mark('delete')}`);
        await expect(page.getByText(QUESTION)).toBeVisible({ timeout: UI_READY });
        await settled(page);
        expect((await datasets()).map((row) => row.name)).toEqual([`e2e-graded-${suffix}`, `e2e-old-${suffix}`]);
        await say(page, 'yes');
        await expect(page.getByText(mark('gone'))).toBeVisible({ timeout: UI_READY });
        await settled(page);
        expect((await datasets()).map((row) => row.name)).toEqual([`e2e-graded-${suffix}`]);
        await expectEngine();
      });

      await test.step('Stop ends the reply, and the next message is answered', async () => {
        await say(page, `Count to eighty ${mark('stop')}`);
        await expect(page.getByText(/\bword6\b/)).toBeVisible({ timeout: UI_READY });
        await page.getByTitle('Stop', { exact: true }).click();
        await settled(page);
        await expect.poll(() => scriptedCalls(scenario).filter((call) => call.aborted).length, POLL.SPAN_VISIBLE).toBe(1);
        await expect(page.getByText(/\bword80\b/)).toHaveCount(0);
        await say(page, 'And now in one sentence, please');
        await expect(page.getByText(mark('next'))).toBeVisible({ timeout: UI_READY });
        await settled(page);
        await expectEngine();
      });

      await test.step('an agent eval grades a row on the same loop', async () => {
        await actor.api.post('/model-hub/custom_models/create/', { model_provider: 'openai', model_name: MODEL,
          input_token_cost: 0, output_token_cost: 0, config_json: { key: E2E.gatewayInternalKey, api_base: GATEWAY } });
        const template = await actor.api.post<{ result: { id: string } }>('/model-hub/eval-templates/create-v2/', {
          name: `e2e-answers-${suffix}`, eval_type: 'agent', mode: 'agent', output_type: 'pass_fail', pass_threshold: 0.5,
          model: MODEL, instructions: 'Does {{answer}} answer {{question}}?', check_internet: false, error_localizer_enabled: false });
        const stored = await readDataset(actor, graded.datasetId);
        await actor.api.post(`/model-hub/develops/${graded.datasetId}/add_user_eval/`, {
          name: `e2e-answers-${suffix}`, template_id: template.result.id, model: MODEL, run: true,
          config: { mapping: { question: columnId(stored, 'question'), answer: columnId(stored, 'answer') }, config: {} } });
        type Cell = { status: string; value: string; value_infos: unknown };
        const cell = async () => (await probe.pg<Cell>(
          `SELECT c.status, c.value, c.value_infos FROM model_hub_cell c JOIN model_hub_column k ON k.id = c.column_id
            WHERE c.dataset_id = $1 AND k.source = 'evaluation' AND c.deleted = false`, [graded.datasetId]))[0];
        await expect.poll(async () => (await cell())?.status, { ...POLL.EVAL_RESULT, timeout: 180_000 }).toBe('pass');
        const done = await cell();
        expect(done.value).toBe('Failed');
        // Stored as JSON in JSON.
        const read = (value: unknown): Record<string, unknown> => (typeof value === 'string' ? read(JSON.parse(value)) : value as Record<string, unknown>);
        const { agent_metadata: made } = read(read(done.value_infos).metadata);
        if (engine === 'python') expect(made).not.toHaveProperty('engine');
        else expect(made).toMatchObject({ engine, profile: 'v2', takeover: null });

        await page.getByRole('navigation').getByRole('link', { name: 'Dataset', exact: true }).click({ timeout: UI_READY });
        await page.getByText(`e2e-graded-${suffix}`, { exact: true }).first().click({ timeout: UI_READY });
        await expect(page.locator('.ag-cell').filter({ hasText: /^Failed/ }).first()).toBeVisible({ timeout: UI_READY });
      });
    } finally {
      clearChatScript(scenario);
    }
  });
}
