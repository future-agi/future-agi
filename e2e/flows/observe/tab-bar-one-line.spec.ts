import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { sendTrace } from '../../lib/otlp';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

const SAVED_VIEWS_PATH = '/tracer/saved-views/';
const UI_READY = 60_000;
// A real layout check: jsdom has no layout engine, so the unit tests only pin CSS.
const EDGE_TOLERANCE = 1;
const VIEWPORTS = [{ width: 1280, height: 800 }, { width: 1440, height: 900 }];

type Box = { x: number; y: number; width: number; height: number };
const overlaps = (a: Box, b: Box) =>
  a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;

test('OBS-E2E-067: the observe tab bar and its toolbar fit the content width at laptop widths', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-067', area: 'observe',
    userGoal: 'With saved views, the tabs, the create-view button and every toolbar control stay inside the content width at 1280 and 1440 pixels without covering each other or scrolling the page sideways',
    steps: ['seed a trace so a project auto-creates',
            'save two views on the traces tab through the API',
            'open the traces tab at 1280x800 and at 1440x900',
            'measure the page width, the tabs, the create-view button and the toolbar controls'],
    backendChecks: ['both saved views persist for the project before the page is measured'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  test.setTimeout(240_000);
  const req = await request.newContext();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-tabbar-${suffix}`;

  const seeded = await sendTrace(req, {
    collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
    secretKey: actor.secretKey, projectName, rootName: `e2e.tabbar-${suffix}`,
  });
  await expect.poll(async () => {
    const rows = await probe.ch<{ n: string }>(
      'SELECT count() AS n FROM spans FINAL WHERE trace_id = {t:String}', { t: seeded.traceId });
    return Number(rows[0].n);
  }, POLL.SPAN_VISIBLE).toBe(seeded.spanIds.length);
  const projects = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2', [projectName, actor.organizationId]);
  expect(projects).toHaveLength(1);
  const projectId = projects[0].id;

  const viewNames = [`Slow traces ${suffix}`, `Errors ${suffix}`];
  for (const name of viewNames) {
    await actor.api.post(SAVED_VIEWS_PATH, { project_id: projectId, name, tab_type: 'traces' });
  }
  const saved = await probe.pg<{ n: string }>(
    'SELECT count(*) AS n FROM tracer_saved_view WHERE project_id = $1 AND NOT deleted', [projectId]);
  expect(Number(saved[0].n)).toBe(2);

  for (const viewport of VIEWPORTS) {
    await test.step(`${viewport.width}x${viewport.height}: tabs and toolbar fit the content width`, async () => {
      await page.setViewportSize(viewport);
      await page.goto(`/dashboard/observe/${projectId}/llm-tracing?tab=traces`, { waitUntil: 'domcontentloaded' });
      const create = page.locator('[data-create-view-btn]');
      const slot = page.locator('#observe-toolbar-slot');
      await expect(create).toBeVisible({ timeout: UI_READY });
      await expect(slot.locator('button, input').first()).toBeVisible({ timeout: UI_READY });
      for (const name of viewNames) {
        await expect(page.locator('[data-observe-tab-strip]').getByText(name)).toBeVisible({ timeout: UI_READY });
      }

      // Nothing widens the page: no sideways scroll of the document or <main>.
      const widths = await page.evaluate(() => {
        const main = document.querySelector('main');
        return {
          doc: document.documentElement.scrollWidth,
          viewport: window.innerWidth,
          mainScroll: main ? main.scrollWidth : 0,
          mainClient: main ? main.clientWidth : 0,
        };
      });
      expect(widths.doc, `document ${widths.doc}px wide in a ${widths.viewport}px window`)
        .toBeLessThanOrEqual(widths.viewport);
      expect(widths.mainScroll, `<main> scrolls ${widths.mainScroll}px in ${widths.mainClient}px`)
        .toBeLessThanOrEqual(widths.mainClient + EDGE_TOLERANCE);

      // The tab row is the content box the tabs and the toolbar must stay in.
      const row = (await slot.locator('xpath=../..').boundingBox())!;
      expect(row).toBeTruthy();
      const inside = (b: Box) =>
        b.x >= row.x - EDGE_TOLERANCE && b.x + b.width <= row.x + row.width + EDGE_TOLERANCE
        && b.x + b.width <= viewport.width;

      const plus = (await create.boundingBox())!;
      expect(inside(plus), `create-view button ${JSON.stringify(plus)} outside the row ${JSON.stringify(row)}`).toBe(true);

      // The fixed tabs and both saved views are fully in view.
      const tabs = [page.locator('[data-fixed-section]').getByRole('button', { name: 'Trace', exact: true }),
        ...viewNames.map((name) => page.locator('[data-observe-tab-strip]').getByText(name))];
      for (const tab of tabs) {
        const b = (await tab.boundingBox())!;
        expect(b && inside(b), `tab ${JSON.stringify(b)} outside the row ${JSON.stringify(row)}`).toBe(true);
      }

      // Every toolbar control is inside the row and clear of the create-view button.
      const controls = await slot.locator('button:visible, input:visible').all();
      expect(controls.length).toBeGreaterThan(0);
      for (const control of controls) {
        const b = await control.boundingBox();
        if (!b || b.width === 0) continue;
        expect(inside(b), `toolbar control ${JSON.stringify(b)} outside the row ${JSON.stringify(row)}`).toBe(true);
        expect(overlaps(plus, b), `create-view button ${JSON.stringify(plus)} overlaps a toolbar control ${JSON.stringify(b)}`)
          .toBe(false);
      }
    });
  }
  await req.dispose();
});
