import { request, type Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { provisionActor } from '../../lib/provisioning';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/utils/axios.js endpoints.project.traceSessionQuery, read by
// frontend/src/sections/projects/TracesDrawer/useSessionWords.ts, ten traces a page.
const SESSION_QUERY = (id: string) => `/tracer/trace-session/${id}/query/`;
const PAGE_SIZE = 10;
const TRACE_COUNT = PAGE_SIZE + 4;
// Its turn is on the second page, so the address has to find it there.
const WANTED = 12;
const GAP_NS = 2_000_000_000n;
const UI_READY = 60_000;
// accounts/views/workspace_management.py ManageTeamView.post (lib/page-sign-in.ts): without it
// signing in ends on the page that names the organization.
const ORG_SETUP = '/accounts/team/users/';

test.use({ viewport: { width: 1440, height: 900 } });

type SessionPage = { result: { response: { trace_id: string }[] } };

test('OBS-E2E-080: a session has an address that opens it at one of its turns, for those who may see it', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-080', area: 'observe',
    userGoal: 'A developer sends somebody the link to one turn of a long session, and it opens there',
    steps: [
      'ingest a 14-trace session and sign in through the page',
      'reach the session by clicks: Tracing, the project, Sessions, its row',
      'read on to turn 12 and copy its link',
      'open the link in a new tab, which shows the session at turn 12 as a page of its own',
      'close it and arrive at the sessions of that project',
      'open the same link as somebody of another organization',
    ],
    backendChecks: [
      'the copied address names the project, the session and the trace of turn 12',
      'the page reads the first page of the session and the one that holds the turn, no other',
      'for somebody else the session query refuses the session and gives nothing of it away',
    ],
  }),
}, async ({ page, actor, probe, browser }, testInfo) => {
  // One SPAN_VISIBLE poll (15 s) + eight UI_READY steps (8 x 60 s) + 60 s seeding and I/O headroom.
  test.setTimeout(555_000);
  page.setDefaultTimeout(UI_READY);
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  const req = await request.newContext({ baseURL: E2E.apiUrl });
  try {
    const prefix = `e2e-obs80-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const projectName = `${prefix}-project`;
    const base = BigInt(Date.now() - 120_000) * 1_000_000n;
    const traceIds: string[] = [];
    for (let i = 0; i < TRACE_COUNT; i++) {
      const attrs = { 'session.id': `${prefix}-session` };
      const start = base + BigInt(i) * GAP_NS;
      const seeded = await sendTrace(req, {
        collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
        projectName, rootName: `${prefix}-trace-${i + 1}`,
        startTimeUnixNano: start, endTimeUnixNano: start + 500_000_000n,
        resourceAttributes: { project_type: 'observe' },
        rootAttributes: { ...attrs, 'input.value': `${prefix} question ${i + 1}.`, 'output.value': `${prefix} reply ${i + 1}.` },
        childAttributes: attrs,
      });
      traceIds.push(seeded.traceId);
    }
    const [{ id: projectId }] = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
      [projectName, actor.organizationId, actor.workspaceId]);
    await expect.poll(async () => Number((await probe.ch<{ n: string }>(
      'SELECT count() AS n FROM spans FINAL WHERE project_id = {p:UUID}', { p: projectId }))[0].n),
    POLL.SPAN_VISIBLE).toBe(2 * TRACE_COUNT);
    const [{ sid }] = await probe.ch<{ sid: string }>(`SELECT toString(trace_session_id) AS sid
      FROM trace_sessions FINAL WHERE project_id = {p:UUID} AND is_deleted = 0`, { p: projectId });
    await testInfo.attach('seeded-session', { body: JSON.stringify({ projectId, sid, traceIds }), contentType: 'application/json' });

    const turnOf = (where: Page, n: number) =>
      where.locator(`[data-testid="session-trace"][data-trace-id="${traceIds[n - 1]}"]`);
    // Which pages of the session's words this tab reads.
    const pagesRead = (where: Page) => {
      const pages: number[] = [];
      where.on('request', r => {
        if (r.method() !== 'POST' || new URL(r.url()).pathname !== SESSION_QUERY(sid)) return;
        const body = r.postDataJSON() as { page_number?: number; navigation?: string };
        if (body.navigation !== 'only') pages.push(Number(body.page_number));
      });
      return pages;
    };

    await test.step('UI: sign in and reach the session by clicks', async () => {
      await signInThroughPage(page, actor);
      await page.getByRole('link', { name: 'Tracing', exact: true }).click();
      await page.getByPlaceholder('Search').fill(projectName);
      await page.getByText(projectName, { exact: true }).first().click();
      await page.getByRole('tab', { name: /^Sessions/ }).click();
      await page.locator(`.ag-row[row-id="${sid}"] [col-id="session_id"]:visible`).click();
      await expect(turnOf(page, 1)).toBeVisible({ timeout: UI_READY });
    }, { timeout: 2 * UI_READY });

    let address = '';
    await test.step('UI: copy the link of turn 12', async () => {
      const screen = page.getByRole('dialog', { name: 'Session', exact: true });
      // Its page comes in as one reads on.
      await screen.getByTestId('session-conversation-stream').hover();
      await expect(async () => {
        await page.mouse.wheel(0, 4000);
        await expect(turnOf(page, TRACE_COUNT)).toBeInViewport({ timeout: 2_000 });
      }).toPass({ timeout: UI_READY });
      await turnOf(page, WANTED).hover();
      await turnOf(page, WANTED).getByRole('button', { name: `Copy link to turn ${WANTED}`, exact: true }).click();
      await expect(page.getByText(`Link to turn ${WANTED} copied`, { exact: true }).first()).toBeVisible({ timeout: UI_READY });
      // Read back the way anybody would: pasted.
      await screen.getByRole('button', { name: 'Search messages', exact: true }).click();
      const field = screen.getByRole('textbox', { name: 'Search messages', exact: true });
      await field.press('ControlOrMeta+V');
      await expect(field).toHaveValue(/\/session\//, { timeout: UI_READY });
      address = await field.inputValue();
      const url = new URL(address);
      expect(url.pathname).toBe(`/dashboard/observe/${projectId}/session/${sid}`);
      expect(Object.fromEntries(url.searchParams)).toEqual({ trace: traceIds[WANTED - 1], turn: String(WANTED) });
    }, { timeout: UI_READY });

    await test.step('UI/API: the link opens the session at that turn, as a page of its own', async () => {
      const tab = await page.context().newPage();
      const pages = pagesRead(tab);
      // journey: a link that was sent is the feature under test
      await tab.goto(address, { waitUntil: 'domcontentloaded' });
      const turn = turnOf(tab, WANTED);
      await expect(turn).toBeInViewport({ timeout: UI_READY });
      await expect(turn).toHaveAttribute('data-selected', 'true', { timeout: UI_READY });
      await expect(turn.getByText(`${prefix} reply ${WANTED}.`, { exact: true })).toBeVisible({ timeout: UI_READY });
      expect(pages).toEqual([0, 1]);
      // The product's menu stands beside it, and no list to go through.
      await expect(tab.getByRole('link', { name: 'Tracing', exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(tab.getByRole('button', { name: 'Next', exact: true })).toHaveCount(0);
      await testInfo.attach('own-page', { body: await tab.screenshot(), contentType: 'image/png' });
      await tab.getByRole('button', { name: 'Close (Esc)', exact: true }).click();
      await expect(tab).toHaveURL(url => url.pathname === `/dashboard/observe/${projectId}/sessions`, { timeout: UI_READY });
      await expect(tab.locator(`.ag-row[row-id="${sid}"] [col-id="session_id"]:visible`)).toBeVisible({ timeout: UI_READY });
      await tab.close();
    }, { timeout: 2 * UI_READY });

    await test.step('UI/API: somebody of another organization learns nothing from it', async () => {
      const other = await provisionActor(req, `p${testInfo.workerIndex}-other`);
      await other.api.post(ORG_SETUP, { org_name: `${prefix}-other-org` });
      const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      try {
        const theirs = await context.newPage();
        theirs.setDefaultTimeout(UI_READY);
        await signInThroughPage(theirs, other);
        const refused = theirs.waitForResponse(r => new URL(r.url()).pathname === SESSION_QUERY(sid)
          && r.request().method() === 'POST', { timeout: UI_READY });
        // journey: a link that was sent is the feature under test
        await theirs.goto(address, { waitUntil: 'domcontentloaded' });
        const response = await refused;
        expect(response.status()).toBe(400);
        const body = await response.text();
        for (const secret of [prefix, projectId, ...traceIds]) expect(body).not.toContain(secret);
        const missing = theirs.getByTestId('session-missing');
        await expect(missing).toContainText('Session not found', { timeout: UI_READY });
        await expect(missing).toContainText('switch to their workspace');
        await expect(theirs.getByTestId('session-trace')).toHaveCount(0);
        await testInfo.attach('not-theirs', { body: await theirs.screenshot(), contentType: 'image/png' });
      } finally { await context.close(); }
    }, { timeout: 3 * UI_READY });

    // The session itself is as it was: opening it by its address wrote nothing.
    const page0 = await actor.api.post<SessionPage>(SESSION_QUERY(sid), { page_number: 0, page_size: PAGE_SIZE });
    expect(page0.result.response.map(r => r.trace_id)).toEqual(traceIds.slice(0, PAGE_SIZE));
  } finally {
    await req.dispose();
  }
});
