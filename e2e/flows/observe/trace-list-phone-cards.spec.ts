import { mkdirSync } from 'node:fs';
import path from 'node:path';
import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace, type SeededTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// The list request TraceGrid issues (frontend utils/axios.js → list_traces_of_session).
const TRACE_LIST = '/tracer/trace/list_traces_of_session/';
const UI_READY = 60_000;
// Below MUI sm (640px) TraceGrid renders one TraceCard per trace.
const PHONES = [{ width: 390, height: 844 }, { width: 360, height: 780 }] as const;
const SHOT_DIR = process.env.SHOT_DIR ?? 'test-results';

// OTLP status codes: 1 = OK, 2 = ERROR; the collector stores them as 'OK' / 'ERROR'.
const SEEDS = [
  { name: 'phone-card-ok-1', code: 1 }, { name: 'phone-card-ok-2', code: 1 },
  { name: 'phone-card-ok-3', code: 1 },
  { name: 'phone-card-error-1', code: 2 }, { name: 'phone-card-error-2', code: 2 },
] as const;
const label = (code: 1 | 2) => (code === 2 ? 'ERROR' : 'OK');

test('OBS-E2E-068: Observe traces list on a phone shows cards with their status in view', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-068', area: 'observe',
    userGoal: 'A developer on a phone reads each trace as a card, sees its OK or Error status without scrolling sideways, and opens one',
    steps: [
      'send three OK traces and two Error traces into a fresh project through OTLP',
      'open the project traces list at 390x844 and at 360x780',
      'read one card per trace with its status label inside the screen width',
      'focus the first card name and press Enter to open the trace detail drawer',
    ],
    backendChecks: [
      'every seeded root span is stored in CH spans FINAL with status OK or ERROR as sent',
      'the project is auto-created in PG tracer_project for the actor org and workspace',
      'the Observe trace-list endpoint returns exactly the five seeded trace IDs',
    ],
    browserChecks: [
      'each card status is visible and lies within x >= 0 and x + width <= viewport width',
      'the document is no wider than the viewport, and both OK and ERROR labels show',
      'the card itself, not the table behind it, is topmost under its checkbox',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE polls + two viewports of UI_READY waits + the drawer.
  test.setTimeout(300_000);
  page.setDefaultTimeout(UI_READY);
  const projectName = `e2e-phone-cards-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const req = await request.newContext();
  const seeded: { name: string; code: 1 | 2; trace: SeededTrace }[] = [];
  for (const s of SEEDS) {
    const trace = await sendTrace(req, {
      collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey, secretKey: actor.secretKey,
      projectName, rootName: s.name, rootStatus: { code: s.code },
    });
    seeded.push({ name: s.name, code: s.code, trace });
  }
  await req.dispose();

  const projectId = await test.step('storage: root statuses, project, trace list', async () => {
    for (const s of seeded) {
      await expect.poll(async () => (await probe.ch<{ status: string }>(
        'SELECT status FROM spans FINAL WHERE trace_id = {t:String} AND id = {s:String}',
        { t: s.trace.traceId, s: s.trace.spanIds[0] })).map((r) => r.status), POLL.SPAN_VISIBLE)
        .toEqual([label(s.code)]);
    }
    const projects = await probe.pg<{ id: string }>(
      'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2 AND workspace_id = $3',
      [projectName, actor.organizationId, actor.workspaceId]);
    expect(projects).toHaveLength(1);
    const id = projects[0].id;
    await expect.poll(async () => {
      const res = await actor.api.get<{ result: { table: { trace_id: string }[] } }>(TRACE_LIST, {
        project_id: id, page_number: 0, page_size: 25, filters: '[]',
      });
      return res.result.table.map((r) => r.trace_id).sort();
    }, POLL.SPAN_VISIBLE).toEqual(seeded.map((s) => s.trace.traceId).sort());
    return id;
  });

  mkdirSync(SHOT_DIR, { recursive: true });
  for (const vp of PHONES) {
    await test.step(`UI ${vp.width}x${vp.height}: one card per trace, status inside the screen`, async () => {
      await page.setViewportSize(vp);
      await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces`, { waitUntil: 'domcontentloaded' });
      // Primary and compare grids both stay mounted; only the visible one counts.
      const cards = page.getByTestId('trace-card').filter({ visible: true });
      await expect(cards.first()).toBeVisible({ timeout: UI_READY });
      await expect.poll(() => cards.count(), { timeout: UI_READY }).toBeGreaterThanOrEqual(seeded.length);

      for (const s of seeded) {
        const card = cards.filter({ has: page.getByRole('button', { name: s.name, exact: true }) });
        await expect(card).toHaveCount(1);
        await expect(card.getByTestId('trace-card-status')).toHaveText(new RegExp(`^\\s*${label(s.code)}\\s*$`, 'i'));
      }

      const n = await cards.count();
      for (let i = 0; i < n; i += 1) {
        const status = cards.nth(i).getByTestId('trace-card-status');
        await expect(status).toBeVisible();
        const box = await status.boundingBox();
        expect(box, `card ${i} status has a box`).not.toBeNull();
        expect(box!.x, `card ${i} status left edge`).toBeGreaterThanOrEqual(0);
        expect(box!.x + box!.width, `card ${i} status right edge`).toBeLessThanOrEqual(vp.width);
      }
      const statuses = page.getByTestId('trace-card-status').filter({ visible: true });
      await expect(statuses.filter({ hasText: /^\s*OK\s*$/i }).first()).toBeVisible();
      await expect(statuses.filter({ hasText: /^\s*ERROR\s*$/i }).first()).toBeVisible();
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(vp.width);

      // A tap on the card checkbox reaches it (nothing of the table covers it).
      const tapBox = await cards.first().getByRole('checkbox').boundingBox();
      expect(tapBox, 'first card checkbox has a box').not.toBeNull();
      const onTop = await page.evaluate(([x, y]) => {
        const el = document.elementFromPoint(x, y);
        return Boolean(el?.closest('[data-testid="trace-card"]'));
      }, [tapBox!.x + tapBox!.width / 2, tapBox!.y + tapBox!.height / 2]);
      expect(onTop, 'the card is the topmost element under its checkbox').toBe(true);
      await page.screenshot({ path: path.join(SHOT_DIR, `trace-cards-${vp.width}x${vp.height}.png`), fullPage: true });
    });
  }

  await test.step('UI: Enter on the first card name opens the trace detail drawer', async () => {
    const first = page.getByTestId('trace-card').filter({ visible: true }).first();
    const nameButton = first.getByRole('button', { name: /^phone-card-/ });
    const name = await nameButton.getAttribute('aria-label');
    const target = seeded.find((s) => s.name === name);
    expect(target, `first card names a seeded trace (${name})`).toBeDefined();
    await nameButton.focus();
    await expect(nameButton).toBeFocused();
    await page.keyboard.press('Enter');
    const drawer = page.locator('.MuiDrawer-paper:visible')
      .filter({ has: page.getByTitle(target!.trace.traceId, { exact: true }) });
    await expect(drawer).toBeVisible({ timeout: UI_READY });
    await expect(drawer.getByRole('button', { name: 'Copy Trace ID' })).toBeVisible();
  });
});
