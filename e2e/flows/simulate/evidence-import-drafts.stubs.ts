import type { Page } from '@playwright/test';
import { addAnswer, caseDetail, draftedReview, type StubCase } from './evidence-import-drafts.payload';

// Serves the drafting an import would get from the builder (see the payload's note),
// for the import the page itself creates. The create POST stays real: its answer names
// the case ids the stubs then use. Returns what the add was asked to add.
export async function stubDrafting(page: Page, opts: { environmentId: string; projectId: string }) {
  const base = `/simulate/api/harness-environments/${opts.environmentId}/evidence-imports/`;
  let created: { id: string; cases: StubCase[] } | null = null;
  const added: string[][] = [];
  page.on('response', async (response) => {
    if (response.request().method() === 'POST' && new URL(response.url()).pathname === base && response.ok())
      created = await response.json();
  });
  const review = () => {
    if (!created) throw new Error('stubDrafting: a drafting read came before the import was created');
    return draftedReview(created.id, opts.projectId, created.cases);
  };
  const under = (tail: RegExp) => (url: URL) => url.pathname.startsWith(base) && tail.test(url.pathname.slice(base.length));

  await page.route(under(/^[^/]+\/draft\/$/), (route) => route.fulfill({ status: 202, json: review() }));
  await page.route(under(/^[^/]+\/review\/$/), (route) => route.fulfill({ json: review() }));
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
