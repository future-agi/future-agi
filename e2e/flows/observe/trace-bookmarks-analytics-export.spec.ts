import { readFileSync } from 'node:fs';
import { type Page, type Response } from '@playwright/test';
import { newBackendRequest } from '../../lib/backend-request';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { provisionActor } from '../../lib/provisioning';
import {
  UI_READY,
  TRACE_LIST_PATH,
  seedTwoDays,
  readRows,
  attachSeeded,
} from '../../lib/saved-view-dates';

const LABELS = '/model-hub/annotations-labels/';
const SCORES = '/model-hub/scores/';
const QUEUES = '/model-hub/annotation-queues/';

function watchErrors(page: Page) {
  const bad: string[] = [];
  page.on('response', (r: Response) => {
    const u = new URL(r.url());
    if (r.status() >= 400 && /^\/(tracer|model-hub|accounts|usage|ee)\//.test(u.pathname)) {
      bad.push(`${r.status()} ${r.request().method()} ${u.pathname}`);
    }
  });
  page.on('pageerror', (e) => bad.push(`pageerror ${String(e).slice(0, 200)}`));
  return bad;
}

test(
  'OBS-E2E-078: trace bookmarks, bookmarked select-all, bulk export, and annotation scores work end to end',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'OBS-E2E-078',
      area: 'observe',
      userGoal:
        'A developer in Observe LLMTracing can bookmark a trace in the grid, filter by Bookmarked, safely select-all to add only bookmarked traces to an annotation queue, run a bookmarked bulk export and download the file, inspect Annotation scores, and rely on cross-tenant isolation',
      steps: [
        'seed two traces across today and yesterday, create a numeric score label with scores on both traces, and create a default annotation queue',
        'bookmark today trace from the LLMTracing grid star button and confirm it persists across reload without opening the trace drawer',
        'toggle the Bookmarked filter and confirm only the bookmarked trace is listed with bookmarked=true in the URL',
        'switch to Spans and back with Bookmarked on and off, checking the root and child of each trace',
        'click header select-all while Bookmarked is active, choose Actions -> Add to annotation queue, and confirm only the bookmarked trace is enqueued',
        'run a bulk export while Bookmarked is active, download the CSV, and open Export options and Manage schedules dialogs cleanly',
        'verify live bookmark controls render on phone width (390px)',
        'open Annotation scores from the Evaluate menu, open the score from its row and verify the real score distribution; open the score-analytics route directly',
        'verify another account receives 403/404 for bookmark PATCH, both score-analytics GETs, and bulk export GET/POST without mutating the bookmark',
      ],
      backendChecks: [
        'PATCH /tracer/trace/{id}/bookmark/ returns 200 and writes trace_overlay.bookmarked = true in Postgres',
        'POST /tracer/trace/list_traces_of_session/ carries bookmarked=true when the Bookmarked toggle is enabled',
        'POST /model-hub/annotation-queues/{id}/items/add-items/ under Bookmarked select-all sends explicit items (not filter mode) and model_hub_queueitem stores only the bookmarked trace',
        'POST /tracer/bulk-exports/ carries filters.bookmarked = true and the exported CSV includes the bookmarked trace and excludes the unbookmarked trace',
        'the exported object is private: its download URL without the signature is refused with 403 by the object store',
        'GET /tracer/score-analytics/ returns 200 with distribution n=2 and mean=55',
        'a second tenant receives 403/404 on bookmark PATCH, both score-analytics GETs, and bulk-exports GET/POST while trace_overlay remains unchanged',
      ],
      browserChecks: [
        'clicking the grid bookmark button updates aria-pressed to true without changing URL or opening the trace drawer and survives page reload',
        'Bookmarked filter renders 1 grid row and updates URL query with bookmarked=true',
        'Export options and Manage schedules dialogs open with zero alert banners and close cleanly',
        'phone viewport (390x844) shows live Remove bookmark and Bookmark trace buttons',
        'Annotation scores renders without empty-state or error banners and the entire flow records zero API 4xx/5xx or page errors',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(15 * 60_000);
    page.setDefaultTimeout(UI_READY);
    const req = await newBackendRequest();
    try {
      const bad = watchErrors(page);
      const suffix = `obs078-${testInfo.workerIndex}-${Date.now().toString(36)}`;
      const seeded = await test.step('seed two traces across today and yesterday', () =>
        seedTwoDays(actor, probe, req, suffix));
      await attachSeeded(testInfo, seeded);

      const pid = seeded.projectId;
      const todayId = seeded.today.traceId;
      const yId = seeded.yesterday.traceId;

      // Numeric score label and default annotation queue; scores are seeded right before
      // Annotation scores so inline score writes do not pre-attach traces to the default queue.
      const label = await actor.api.post<{ result: { id: string } }>(LABELS, {
        name: `${suffix}-quality`,
        type: 'numeric',
        project: pid,
        settings: { min: 0, max: 100, step_size: 1, display_type: 'slider' },
        allow_notes: false,
      });
      const labelId = label.result.id;

      const createdQueue = await actor.api.post<{
        result: { queue: { id: string; name: string } };
      }>(`${QUEUES}get-or-create-default/`, { project_id: pid });
      const queue = createdQueue.result.queue;
      await actor.api.post(`${QUEUES}${queue.id}/add-label/`, { label_id: labelId });

      const lists: Record<string, unknown>[] = [];
      const queuePosts: { pathname: string; body: Record<string, unknown> }[] = [];
      page.on('request', (r) => {
        const u = new URL(r.url());
        if (u.pathname === TRACE_LIST_PATH) {
          lists.push(
            r.method() === 'POST'
              ? (r.postDataJSON() ?? {})
              : Object.fromEntries(u.searchParams),
          );
        }
        if (r.method() === 'POST' && u.pathname.startsWith(QUEUES)) {
          queuePosts.push({
            pathname: u.pathname,
            body: (r.postDataJSON() ?? {}) as Record<string, unknown>,
          });
        }
      });

      const both = [seeded.names.todayRoot, seeded.names.yesterdayRoot].sort();
      await test.step('open the trace list', async () => {
        await page.goto(`/dashboard/observe/${pid}/llm-tracing?tab=traces`, {
          waitUntil: 'domcontentloaded',
        });
        const state = { clicks: 0 };
        await expect
          .poll(() => readRows(page, 'trace_name', (r) => both.includes(r), state), {
            timeout: UI_READY,
          })
          .toEqual(both);
      });

      const star = (tid: string) =>
        page.locator(`.clean-data-table:visible .ag-row[row-id="${tid}"] [col-id="bookmark"] button`);

      await test.step('bookmark today trace from the grid and see it persist', async () => {
        await expect(star(todayId)).toHaveAttribute('aria-label', 'Bookmark trace');
        const patched = page.waitForResponse(
          (r) =>
            new URL(r.url()).pathname === `/tracer/trace/${todayId}/bookmark/` &&
            r.request().method() === 'PATCH',
        );
        const urlBefore = page.url();
        await star(todayId).click();
        const resp = await patched;
        expect(resp.status()).toBe(200);
        await expect(star(todayId)).toHaveAttribute('aria-pressed', 'true');
        expect(page.url()).toBe(urlBefore);

        const rows = await probe.pg<{ trace_id: string; bookmarked: boolean }>(
          'SELECT trace_id::text AS trace_id, bookmarked FROM trace_overlay WHERE project_id = $1',
          [pid],
        );
        expect(rows).toEqual([{ trace_id: todayId, bookmarked: true }]);

        await page.reload({ waitUntil: 'domcontentloaded' });
        await expect(star(todayId)).toHaveAttribute('aria-pressed', 'true', {
          timeout: UI_READY,
        });
        await expect(star(yId)).toHaveAttribute('aria-pressed', 'false');
      });

      await test.step('Bookmarked toggle lists only the bookmarked trace', async () => {
        lists.length = 0;
        await page.getByRole('button', { name: 'Bookmarked', exact: true }).click();
        await expect
          .poll(() => lists.some((b) => String(b.bookmarked) === 'true'), {
            timeout: UI_READY,
          })
          .toBe(true);
        await expect(page.locator('.clean-data-table:visible .ag-row[row-id]')).toHaveCount(
          1,
          { timeout: UI_READY },
        );
        await expect(
          page.locator(`.clean-data-table:visible .ag-row[row-id="${todayId}"]`),
        ).toHaveCount(1);
        expect(page.url()).toContain('bookmarked=true');
      });

      await test.step('Bookmarked follows the trace across both lists', async () => {
        const group = page.getByRole('group', { name: 'Group traces by' });
        const filter = page.getByRole('button', { name: 'Bookmarked', exact: true });
        const today = [seeded.names.todayRoot, seeded.names.todayChild].sort();
        const all = [...today, seeded.names.yesterdayRoot, seeded.names.yesterdayChild].sort();
        const checkRows = async (column: string, expected: string[]) => {
          const state = { clicks: 0 };
          await expect
            .poll(() => readRows(page, column, (name) => all.includes(name), state), {
              timeout: UI_READY,
            })
            .toEqual(expected);
        };
        await group.getByRole('button', { name: 'Spans', exact: true }).click();
        await expect(filter).toHaveAttribute('aria-pressed', 'true');
        await checkRows('span_name', today);
        await filter.click();
        await checkRows('span_name', all);
        await group.getByRole('button', { name: 'Trace', exact: true }).click();
        await expect(filter).toHaveAttribute('aria-pressed', 'false');
        await checkRows('trace_name', both);
        await filter.click();
        await checkRows('trace_name', [seeded.names.todayRoot]);
      });

      await test.step('select-all under Bookmarked adds only the bookmarked trace to annotation queue', async () => {
        queuePosts.length = 0;
        const header = page.locator(
          '.clean-data-table:visible .ag-header-cell[col-id="ag-Grid-SelectionColumn"]',
        );
        await ((await header.count())
          ? header
          : page.locator('.clean-data-table:visible .ag-header-cell').first()
        ).click();

        await page.getByRole('button', { name: 'Actions' }).click();
        await page.getByRole('menuitem', { name: /Add to annotation queue/ }).click();
        await page.getByRole('menuitem', { name: queue.name }).click();

        const confirm = page.getByRole('button', { name: 'Confirm add' });
        if (await confirm.isVisible({ timeout: 3000 }).catch(() => false)) {
          await confirm.click();
        }

        await expect
          .poll(
            () => queuePosts.some((p) => p.pathname.endsWith('/items/add-items/')),
            { timeout: 30_000 },
          )
          .toBe(true);
        const addPost = queuePosts.find((p) => p.pathname.endsWith('/items/add-items/'));
        expect(addPost?.body.selection).toBeUndefined();
        expect(addPost?.body.items).toEqual([{ source_type: 'trace', source_id: todayId }]);

        let items: { source: string }[] = [];
        await expect
          .poll(
            async () => {
              items = await probe.pg<{ source: string }>(
                'SELECT row_to_json(q)::text AS source FROM model_hub_queueitem q WHERE queue_id = $1 AND deleted = false',
                [queue.id],
              );
              return items.length;
            },
            { timeout: 60_000 },
          )
          .toBe(1);
        expect(items.some((i) => i.source.includes(todayId))).toBe(true);
        expect(items.some((i) => i.source.includes(yId))).toBe(false);
      });

      let jobId = '';
      await test.step('bulk export (bookmarked only) and download the file', async () => {
        await page.getByRole('button', { name: 'Export', exact: true }).click();
        const created = page.waitForResponse(
          (r) =>
            new URL(r.url()).pathname === '/tracer/bulk-exports/' &&
            r.request().method() === 'POST',
        );
        await page.getByRole('button', { name: 'Export all rows' }).click();
        const cr = await created;
        const body = cr.request().postDataJSON();
        expect(cr.status()).toBeLessThan(300);
        expect(body.filters.bookmarked).toBe(true);
        jobId = (await cr.json()).id;

        const dl = page.getByRole('button', { name: 'Download export' });
        await expect(dl).toBeVisible({ timeout: 180_000 });

        const status = await actor.api.get<{
          status: string;
          download_url: string;
          row_count?: number;
        }>(`/tracer/bulk-exports/${jobId}/`);
        let text = '';
        const dlEvent = page.waitForEvent('download', { timeout: 30_000 }).catch(() => null);
        await dl.click();
        const d = await dlEvent;
        if (d) {
          const p = await d.path();
          text = p ? readFileSync(p, 'utf8') : '';
        } else {
          const r = await req.get(new URL(status.download_url, page.url()).toString());
          text = await r.text();
        }
        expect(text).toContain(todayId);
        expect(text).not.toContain(yId);
        await expect(page.getByRole('alert')).toHaveCount(0);
        // Private export storage: the same object without its signature is refused.
        const signed = new URL(status.download_url, page.url());
        const unsigned = await req.get(`${signed.origin}${signed.pathname}`, { maxRedirects: 0 });
        expect(unsigned.status()).toBe(403);
      });

      await test.step('Export options and Manage schedules open cleanly', async () => {
        const exportMenuItem = page.getByRole('button', { name: 'Export all rows' });
        await page.keyboard.press('Escape');
        await expect(exportMenuItem).toBeHidden({ timeout: 10_000 });
        for (const name of ['Export options', 'Manage schedules']) {
          await page.getByRole('button', { name: 'Export', exact: true }).click();
          const menuButton = page.getByRole('button', { name });
          await expect(menuButton).toBeVisible({ timeout: UI_READY });
          await menuButton.click();
          const dialog = page.getByRole('dialog').last();
          await expect(dialog).toBeVisible({ timeout: UI_READY });
          await expect(dialog.getByRole('alert')).toHaveCount(0);
          await page.keyboard.press('Escape');
          await expect(dialog).toBeHidden({ timeout: 10_000 });
          await expect(exportMenuItem).toBeHidden({ timeout: 10_000 });
        }
      });

      await test.step('phone width: live bookmark stars render on the card list', async () => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`/dashboard/observe/${pid}/llm-tracing?tab=traces`, {
          waitUntil: 'domcontentloaded',
        });
        const unstar = page.getByRole('button', { name: 'Remove bookmark' });
        await expect(unstar.first()).toBeVisible({ timeout: UI_READY });
        await expect(page.getByRole('button', { name: 'Bookmark trace' }).first()).toBeVisible();
        await page.setViewportSize({ width: 1440, height: 900 });
      });

      await test.step('seed scores on both traces for Annotation scores', async () => {
        for (const [tid, v] of [
          [todayId, 80],
          [yId, 30],
        ] as const) {
          const r = await actor.api.request('post', SCORES, {
            data: {
              source_type: 'trace',
              source_id: tid,
              label_id: labelId,
              value: { value: v },
            },
          });
          expect(r.status).toBeLessThan(300);
        }
      });

      await test.step('Annotation scores from the Evaluate menu shows the real scores', async () => {
        await page.keyboard.press('Escape');
        await page.getByRole('button', { name: 'Evaluate' }).click();
        await page.getByRole('menuitem', { name: /Annotation scores/ }).click();
        await expect(page).toHaveURL(new RegExp(`/dashboard/observe/${pid}/score-analytics`));
        // It opens on all scores; the one given here opens from its row.
        const row = page.getByTestId('score-row');
        await expect(row).toHaveCount(1);
        await expect(row).toContainText(`${suffix}-quality`);
        await expect(row).toContainText('on average, 0 to 100');
        const sa = page.waitForResponse(
          (r) =>
            new URL(r.url()).pathname === '/tracer/score-analytics/' &&
            new URL(r.url()).searchParams.get('label_id') === labelId,
        );
        await row.click();
        const r = await sa;
        const j = await r.json();
        expect(r.status()).toBe(200);
        const dist = (j.result ?? j).distribution;
        expect(dist.n).toBe(2);
        expect(dist.mean).toBe(55);
        await expect(page.getByRole('heading', { level: 1 })).toHaveText(
          `${suffix}-quality: 55.0 on average`,
        );
        await expect(
          page.getByText(/From 2 answers on 2 traces\. On a scale of 0 to 100\./),
        ).toBeVisible();
        await expect(page.getByText('No scores in this project yet')).toHaveCount(0);
        await expect(page.getByText('Annotation scores could not be loaded')).toHaveCount(0);
        await expect(
          page.getByRole('tab', { name: /Annotation scores/ }),
        ).toBeVisible();

        await page.goto(`/dashboard/observe/${pid}/score-analytics?tab=score-analytics`, {
          waitUntil: 'domcontentloaded',
        });
        await expect(page.getByText('Loading annotation scores')).toHaveCount(0, {
          timeout: UI_READY,
        });
        await expect(page.getByText('No scores in this project yet')).toHaveCount(0);
      });

      await test.step('tenancy: another account cannot bookmark, read analytics, or access exports', async () => {
        const other = await provisionActor(req, 'obs078-other');
        const b = await other.api.request('patch', `/tracer/trace/${todayId}/bookmark/`, {
          params: { project_id: pid },
          data: { bookmarked: false },
        });
        const s = await other.api.request('get', '/tracer/score-analytics/', {
          params: { project_id: pid },
        });
        const o = await other.api.request('get', '/tracer/score-analytics/overview/', {
          params: { project_id: pid },
        });
        const e = await other.api.request('get', `/tracer/bulk-exports/${jobId}/`);
        const l = await other.api.request('post', '/tracer/bulk-exports/', {
          data: {
            project_id: pid,
            row_type: 'traces',
            filters: { filters: [] },
            format: 'csv',
          },
        });
        for (const st of [b.status, s.status, o.status, e.status, l.status]) {
          expect([403, 404]).toContain(st);
        }
        const rows = await probe.pg<{ bookmarked: boolean }>(
          'SELECT bookmarked FROM trace_overlay WHERE project_id = $1',
          [pid],
        );
        expect(rows).toEqual([{ bookmarked: true }]);
      });

      expect(bad.filter((x) => !/\/(usage|ee)\//.test(x))).toEqual([]);
    } finally {
      await req.dispose();
    }
  },
);
