import { newBackendRequest } from '../../lib/backend-request';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  UI_READY, TRACE_LIST_PATH, attachSeeded, openDefaultList, readRows, seedTwoDays, staleRange, urlDateFilter, viewTab,
} from '../../lib/saved-view-dates';

// Create, read, update and delete (tracer/urls.py `saved-views`). The edit
// window sends a PUT that always carries a config (ViewConfigModal.jsx).
const SAVED_VIEWS_PATH = '/tracer/saved-views/';
const viewPath = (id: string) => `${SAVED_VIEWS_PATH}${id}/`;

interface ViewFilter {
  column_id: string; display_name: string;
  filter_config: { filter_type: string; filter_op: string; filter_value: string[]; col_type: string };
}
interface ViewConfig {
  display: { dateFilter: { dateFilter: string[]; dateOption: string }; columnState?: { colId: string }[] };
  filters: ViewFilter[]; extra_filters: ViewFilter[];
}
interface StoredView {
  id: string; name: string; tab_type: string; visibility: string; updated_at: string; config: ViewConfig;
}

// The wire shape the trace filter panel sends for Trace Name (LLMTracing/common.js).
const traceNameIs = (name: string): ViewFilter => ({
  column_id: 'name', display_name: 'Trace Name',
  filter_config: { filter_type: 'text', filter_op: 'in', filter_value: [name], col_type: 'SYSTEM_METRIC' },
});

test('OBS-E2E-081: editing a saved view that is not open keeps its settings, and editing the open one takes the page\'s', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-081', area: 'observe',
    userGoal: 'Rename a saved view from its tab without opening it first and without changing what it shows, and update the open view to what is on the page',
    steps: ['send one trace today and one yesterday, and save two trace views with different filters, columns and dates',
      'open the first view',
      'right-click the tab of the second view, choose Edit view & template, change only the name and save',
      'go back to the first view and change its date to Past 7D',
      'right-click its own tab, choose Edit view & template, change the name and save'],
    backendChecks: ['the second view has the new name and exactly the stored filters, columns and date it had before',
      'the first view is unchanged by the edit of the second',
      'after its own edit the first view has the new name and the Past 7D date shown on the page, and still its own trace filter',
      'the second view is unchanged by the edit of the first'],
    browserChecks: ['each renamed view shows its new name on its tab'],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // The seed (4 x SPAN_VISIBLE, 60 s) + 9 UI_READY steps (540 s) + headroom.
  test.setTimeout(660_000);
  page.setDefaultTimeout(UI_READY);
  const req = await newBackendRequest();
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const viewIds: string[] = [];
  let projectId = '';
  try {
    const seeded = await test.step('seed a trace now and one yesterday at noon',
      () => seedTwoDays(actor, probe, req, suffix));
    projectId = seeded.projectId;
    const { todayRoot, yesterdayRoot } = seeded.names;
    const createView = async (name: string, config: Record<string, unknown>) => {
      const created = await actor.api.post<{ result: { id: string } }>(SAVED_VIEWS_PATH, {
        project_id: projectId, name, tab_type: 'traces', config,
      });
      viewIds.push(created.result.id);
      return created.result.id;
    };
    const readView = async (id: string) =>
      (await actor.api.get<{ result: StoredView }>(viewPath(id), { project_id: projectId })).result;

    const names = { open: `e2e-open-${suffix}`, other: `e2e-other-${suffix}` };
    const renamed = { open: `e2e-open-renamed-${suffix}`, other: `e2e-other-renamed-${suffix}` };
    const openId = await createView(names.open, {
      display: {
        viewMode: 'graph', dateFilter: { dateFilter: staleRange(400), dateOption: 'Today' },
        columnState: [{ colId: 'trace_name', hide: false, width: 300 }, { colId: 'latency', hide: false, width: 140 }],
      },
      filters: [], extra_filters: [traceNameIs(todayRoot)],
    });
    const otherId = await createView(names.other, {
      display: {
        viewMode: 'graph', dateFilter: { dateFilter: staleRange(500), dateOption: 'Custom' },
        columnState: [{ colId: 'trace_name', hide: false, width: 420 }, { colId: 'latency', hide: true, width: 160 }],
      },
      filters: [], extra_filters: [traceNameIs(yesterdayRoot)],
    });
    // Read back, so the comparison is with what the server stored, not with the request.
    const openBefore = await readView(openId);
    const otherBefore = await readView(otherId);
    await attachSeeded(testInfo, { ...seeded, openBefore, otherBefore });

    const rowsAre = (expected: string[]) => {
      const state = { clicks: 0 };
      return expect.poll(() => readRows(page, 'trace_name', () => true, state), { timeout: UI_READY }).toEqual(expected);
    };
    const renameFromTab = async (id: string, from: string, to: string) => {
      await viewTab(page, from).click({ button: 'right' });
      await page.getByRole('menuitem', { name: 'Edit view & template', exact: true }).click();
      const dialog = page.getByRole('dialog', { name: 'Edit View', exact: true });
      const nameField = dialog.getByRole('textbox', { name: /^Name/ });
      await expect(nameField).toHaveValue(from, { timeout: UI_READY });
      await nameField.fill(to);
      const saved = page.waitForResponse((r) => new URL(r.url()).pathname === viewPath(id)
        && r.request().method() === 'PUT', { timeout: UI_READY });
      await dialog.getByRole('button', { name: 'Save', exact: true }).click();
      expect((await saved).status()).toBe(200);
      await expect(dialog).toBeHidden({ timeout: UI_READY });
      await expect(viewTab(page, to)).toBeVisible({ timeout: UI_READY });
    };

    await test.step('open the first view', async () => {
      await openDefaultList(page, `/dashboard/observe/${projectId}/llm-tracing?tab=traces`,
        TRACE_LIST_PATH, names.open);
      await viewTab(page, names.open).click();
      await rowsAre([todayRoot]);
    });

    await test.step('rename the second view while the first is open', () =>
      renameFromTab(otherId, names.other, renamed.other));

    const otherAfter = await test.step('API: only the name of the second view changed, and nothing of the first', async () => {
      const stored = await readView(otherId);
      expect(stored.name).toBe(renamed.other);
      expect(stored.config).toEqual(otherBefore.config);
      expect({ tab_type: stored.tab_type, visibility: stored.visibility })
        .toEqual({ tab_type: otherBefore.tab_type, visibility: otherBefore.visibility });
      expect(await readView(openId)).toEqual(openBefore);
      return stored;
    });

    await test.step('open the first view again and change its date', async () => {
      // Saving moved the page to the edited view.
      await viewTab(page, names.open).click();
      await rowsAre([todayRoot]);
      await page.getByRole('button', { name: 'Today', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Past 7D', exact: true }).click();
      await expect.poll(() => urlDateFilter(page, 'primaryTraceDateFilter')?.dateOption, { timeout: UI_READY })
        .toBe('7D');
      await rowsAre([todayRoot]);
    });
    const shownDate = urlDateFilter(page, 'primaryTraceDateFilter');

    await test.step('rename the open view', () => renameFromTab(openId, names.open, renamed.open));

    await test.step('API: the open view took the settings of the page, and the second view did not change', async () => {
      const stored = await readView(openId);
      expect(stored.name).toBe(renamed.open);
      expect(stored.config.display.dateFilter).toEqual(shownDate);
      expect([...stored.config.filters, ...stored.config.extra_filters].map((filter) => filter.filter_config.filter_value))
        .toEqual([[todayRoot]]);
      // The page's own column state holds every column, not only the two that were seeded.
      expect(stored.config.display.columnState?.length ?? 0).toBeGreaterThan(2);
      expect(await readView(otherId)).toEqual(otherAfter);
    });
  } finally {
    for (const id of viewIds) {
      await actor.api.request('delete', viewPath(id), { params: { project_id: projectId } });
    }
    await req.dispose();
  }
});
