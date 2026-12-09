import type { Page } from '@playwright/test';
import { fetchRoute } from '../../lib/backend-request';
import { addAnswer, caseDetail, draftedReview, type StubCase } from './evidence-import-drafts.payload';

// Serves the drafting an import would get from the builder (see the payload's note),
// for the import the page itself creates. The create POST stays real: its answer names
// the case ids the stubs then use. Returns what the add was asked to add.
export async function stubDrafting(page: Page, opts: { environmentId: string; projectId: string }) {
  const base = `/simulate/api/harness-environments/${opts.environmentId}/evidence-imports/`;
  let created: { id: string; cases: StubCase[] } | null = null;
  const added: string[][] = [];
  // The create is read here, before the page gets its answer. A response listener reads
  // the body after the page does, so the page's first drafting read could come first.
  await page.route((url) => url.pathname === base, async (route) => {
    if (route.request().method() !== 'POST') return route.fallback();
    const response = await fetchRoute(route);
    if (response.ok()) created = await response.json();
    return route.fulfill({ response });
  });
  const review = (url: string) => {
    if (!created) throw new Error('stubDrafting: a drafting read came before the import was created');
    const importId = new URL(url).pathname.slice(base.length).split('/')[0];
    if (importId !== created.id) throw new Error(`stubDrafting: a drafting read for import ${importId}, not ${created.id}`);
    return draftedReview(created.id, opts.projectId, created.cases);
  };
  const under = (tail: RegExp) => (url: URL) => url.pathname.startsWith(base) && tail.test(url.pathname.slice(base.length));

  await page.route(under(/^[^/]+\/draft\/$/), (route) => route.fulfill({ status: 202, json: review(route.request().url()) }));
  await page.route(under(/^[^/]+\/review\/$/), (route) => route.fulfill({ json: review(route.request().url()) }));
  await page.route(under(/^[^/]+\/cases\/[^/]+\/$/), (route) => {
    const caseId = new URL(route.request().url()).pathname.split('/').at(-2);
    const one = created?.cases.find((c) => c.id === caseId);
    return one ? route.fulfill({ json: caseDetail(one) }) : route.fulfill({ status: 404, json: {} });
  });
  await page.route(under(/^[^/]+\/add\/$/), (route) => {
    added.push((route.request().postDataJSON() as { case_ids: string[] }).case_ids);
    return route.fulfill({ json: addAnswer(created!.id) });
  });
  return { added, created: () => created };
}
