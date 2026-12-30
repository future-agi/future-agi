import { request } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/sections/projects/SQLQuery/api.js sqlApi.run; the body is serializers/sql_query.py SQLRunSerializer.
const SQL_RUN = '/tracer/sql-query/run/';
const UI_READY = 60_000;

type Run = { project_id: string; sql: string; dialect: string };
type Execution = { id: string; state: string; error: string; dialect: string; result: { rows: [string, number][] } };

test('OBS-E2E-085: a developer switches the query editor to ATQL and finds the traces whose tool call failed', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-085', area: 'observe',
    userGoal: 'A developer switches Query from SQL to ATQL, asks for a trajectory plain SQL cannot name, and comes back to the SQL they were writing',
    steps: [
      'ingest one trace whose agent calls a tool that fails and one whose tool call succeeds',
      'sign in, open the project from Tracing and its Query tab, which starts in SQL',
      'run a SQL query that lists the spans of both traces',
      'switch to ATQL and run the same query for AGENT -> TOOL(ERROR), which lists the failed trace only',
      'switch back to SQL, where the first query is still in the editor, and run it again',
    ],
    backendChecks: [
      'TrajectDB holds the four spans with the kinds and statuses the two traces were sent with',
      'each run posts the text in the editor with the language the switch shows',
      'the ATQL execution, read back through the API, is an atql run with the two spans of the failed trace',
      'PostgreSQL keeps one atql execution with the trajectory and only sql executions with the SQL text',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 s + ASYNC_JOB 60 s + sign-in and opening the project 120 s + three runs with two
  // UI_READY waits each (360 s) + 45 s seeding and I/O headroom.
  test.setTimeout(600_000);
  page.setDefaultTimeout(UI_READY);
  const req = await request.newContext({ baseURL: E2E.apiUrl });
  try {
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const projectName = `e2e-atql-${suffix}`;
    // Sorted as the queries sort them: agent-failed, agent-fine, tool-failed, tool-fine.
    const name = (span: 'agent' | 'tool', outcome: 'failed' | 'fine') => `obs85-${span}-${outcome}-${suffix}`;
    const send = (outcome: 'failed' | 'fine') => sendTrace(req, {
      collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey, projectName,
      resourceAttributes: { project_type: 'observe' },
      rootName: name('agent', outcome), rootAttributes: { 'fi.span.kind': 'agent' },
      childName: name('tool', outcome), childAttributes: { 'fi.span.kind': 'tool' },
      childStatus: outcome === 'failed' ? { code: 2, message: 'refund service timed out' } : { code: 1 },
    });
    const failed = await send('failed'), fine = await send('fine');
    const projects = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3 AND NOT deleted',
      [projectName, actor.organizationId, actor.workspaceId]);
    expect(projects).toHaveLength(1);
    const projectId = projects[0].id;
    await testInfo.attach('seeded-traces', {
      body: JSON.stringify({ projectId, projectName, failed, fine }), contentType: 'application/json',
    });
    await expect.poll(() => probe.tdb<{ name: string; kind: string; status: string; trace_id: string }>(
      `SELECT name, observation_type AS kind, status, trace_id FROM spans
       WHERE project_id = {p:String} ORDER BY name`, { p: projectId }), POLL.SPAN_VISIBLE).toEqual([
      { name: name('agent', 'failed'), kind: 'agent', status: 'OK', trace_id: failed.traceId },
      { name: name('agent', 'fine'), kind: 'agent', status: 'OK', trace_id: fine.traceId },
      { name: name('tool', 'failed'), kind: 'tool', status: 'ERROR', trace_id: failed.traceId },
      { name: name('tool', 'fine'), kind: 'tool', status: 'OK', trace_id: fine.traceId },
    ]);

    const sql = 'SELECT name, count() AS n FROM spans GROUP BY name ORDER BY name';
    const atql = "SELECT name, count() AS n FROM spans WHERE TRAJECTORY 'AGENT -> TOOL(ERROR)' GROUP BY name ORDER BY name";
    const everySpan = [name('agent', 'failed'), name('agent', 'fine'), name('tool', 'failed'), name('tool', 'fine')];
    const failedTrace = [name('agent', 'failed'), name('tool', 'failed')];

    // SQLQueryView.jsx: the switch, and the editor's name, which says the language it edits.
    const language = page.getByRole('tablist', { name: 'Query language', exact: true });
    const languageTab = (label: 'SQL' | 'ATQL') => language.getByRole('tab', { name: label, exact: true });
    const expectLanguage = async (label: 'SQL' | 'ATQL') => {
      const other = label === 'SQL' ? 'ATQL' : 'SQL';
      await expect(languageTab(label)).toHaveAttribute('aria-selected', 'true', { timeout: UI_READY });
      await expect(languageTab(other)).toHaveAttribute('aria-selected', 'false');
      await expect(page.getByRole('textbox', { name: new RegExp(`^${label} query editor`) })).toBeVisible({ timeout: UI_READY });
      await expect(page.getByRole('textbox', { name: new RegExp(`^${other} query editor`) })).toHaveCount(0);
      await expect(page.getByText(`Read-only TrajectDB ${label} · Project scoped`, { exact: true })).toBeVisible();
    };
    const write = async (label: 'SQL' | 'ATQL', text: string) => {
      // Monaco paints text over its backing textarea; focus it for keyboard input.
      const editor = page.getByRole('textbox', { name: new RegExp(`^${label} query editor`) });
      await editor.focus();
      await expect(editor).toBeFocused();
      await editor.press('ControlOrMeta+A');
      await page.keyboard.insertText(text);
    };
    /** Presses Run and gives back what was posted and the execution it started. */
    const run = async () => {
      const answered = page.waitForResponse(res => new URL(res.url()).pathname === SQL_RUN
        && res.request().method() === 'POST', { timeout: UI_READY });
      await page.getByRole('button', { name: 'Run query', exact: true }).click();
      const answer = await answered;
      const { project_id, sql: text, dialect } = answer.request().postDataJSON() as Run;
      return { posted: { project_id, sql: text, dialect }, status: answer.status(), job: await answer.json() as Execution };
    };
    const expectRows = async (names: string[]) => {
      const rows = page.getByRole('table', { name: 'SQL query results', exact: true }).locator('tbody tr');
      await expect(rows.locator('td:nth-child(1)')).toHaveText(names, { timeout: UI_READY });
      await expect(rows.locator('td:nth-child(2)')).toHaveText(names.map(() => '1'));
    };

    await test.step('UI: sign in and open the Query tab of the project', async () => {
      await signInThroughPage(page, actor);
      await page.getByRole('link', { name: 'Tracing', exact: true }).click();
      await page.getByPlaceholder('Search').fill(projectName);
      await page.getByText(projectName, { exact: true }).first().click();
      await page.getByRole('tab', { name: 'Query', exact: true }).click();
      await expect(page).toHaveURL(new RegExp(`/dashboard/observe/${projectId}/query(\\?|$)`), { timeout: UI_READY });
      await expectLanguage('SQL');
    }, { timeout: 2 * UI_READY });

    await test.step('UI: a SQL query lists the spans of both traces', async () => {
      await write('SQL', sql);
      const { posted, status } = await run();
      expect(posted).toEqual({ project_id: projectId, sql, dialect: 'sql' });
      expect(status).toBe(202);
      await expectRows(everySpan);
    }, { timeout: 2 * UI_READY });

    const atqlRun = await test.step('UI: ATQL lists the trace whose tool call failed, and no other', async () => {
      await languageTab('ATQL').click();
      await expectLanguage('ATQL');
      await write('ATQL', atql);
      const started = await run();
      expect(started.posted).toEqual({ project_id: projectId, sql: atql, dialect: 'atql' });
      expect(started.status).toBe(202);
      await expectRows(failedTrace);
      return started.job.id;
    }, { timeout: 2 * UI_READY });

    let execution!: Execution;
    await expect.poll(async () => {
      execution = await actor.api.get<Execution>(`/tracer/sql-query/${atqlRun}/`, { project_id: projectId });
      return execution.state === 'failed' ? `failed: ${execution.error}` : execution.state;
    }, POLL.ASYNC_JOB).toBe('succeeded');
    expect(execution.dialect).toBe('atql');
    expect(execution.result.rows).toEqual(failedTrace.map(span => [span, 1]));

    await test.step('UI: back in SQL the first query is still there and lists both traces again', async () => {
      await languageTab('SQL').click();
      await expectLanguage('SQL');
      // Nothing is typed here: what is posted is what the editor kept.
      const { posted } = await run();
      expect(posted).toEqual({ project_id: projectId, sql, dialect: 'sql' });
      await expectRows(everySpan);
    }, { timeout: 2 * UI_READY });

    // tracer/models/sql_query.py SQLExecution. The repeated SQL run may reuse the first one's result.
    const executions = await probe.pg<{ dialect: string; sql: string }>(
      `SELECT DISTINCT dialect, sql FROM tracer_sqlexecution
       WHERE project_id = $1 AND workspace_id = $2 ORDER BY dialect`, [projectId, actor.workspaceId]);
    expect(executions).toEqual([{ dialect: 'atql', sql: atql }, { dialect: 'sql', sql }]);
  } finally {
    await req.dispose();
  }
});
