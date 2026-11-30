import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import type { Page } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Initial load or first paint after one user action.
const UI_READY = 60_000;
// Test-image-only URL (e2e/stack/backend/urls_e2e.py).
const ISSUE_SEED = '/tracer/e2e/feed-issue/';
// issueAnalysis.js: missingAnalysisReason and SAMPLE_TRACE_LIMIT.
const EVAL_EMPTY = 'This issue was grouped from eval results, so the Error Feed stored no likely cause or suggested change for it.';
const ANALYSIS_SAMPLE = '10';
// frontend/src/utils/axios.js: endpoints.falconAI.conversations.
const CONVERSATIONS_PATH = '/falcon-ai/conversations/';

type Seed = { issue_id: string; cluster_id: string };
// FeedDetailCoreSerializer (futureagi/tracer/serializers/feed.py).
type Detail = { result: { description: string | null; fix_hypothesis: string | null; falsifier: string | null } };

const detailPath = (clusterId: string) => `/tracer/feed/issues/${clusterId}/`;

async function openIssue(page: Page, clusterId: string) {
  const [response] = await Promise.all([
    page.waitForResponse((res) => res.request().method() === 'GET' &&
      new URL(res.url()).pathname.endsWith(detailPath(clusterId)), { timeout: UI_READY }),
    page.goto(`/dashboard/error-feed/${clusterId}`, { waitUntil: 'domcontentloaded', timeout: UI_READY }),
  ]);
  expect(response.ok(), 'the real issue-detail request succeeded').toBe(true);
  return (await response.json() as Detail).result;
}

test('ERR-E2E-007: read and export stored Root cause analysis without starting a run', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'ERR-E2E-007',
    area: 'error-feed',
    userGoal: 'Read and download saved analysis without starting an in-depth run, and recognize an eval issue without saved analysis.',
    steps: [
      'Open the seeded scanner issue and select Root cause.',
      'Choose Export, then Analysis, and read the downloaded Markdown.',
      'Open the seeded eval issue and select Root cause.',
    ],
    backendChecks: [
      'The scanner issue detail GET returns the independently seeded description, fix hypothesis and falsifier.',
      'The eval issue detail GET returns null for description, fix hypothesis and falsifier.',
      'No Falcon conversations POST is attempted while opening either issue, reading Root cause or exporting Analysis.',
    ],
    browserChecks: [
      'Root cause shows each stored scanner value beside its label.',
      'The Analysis download uses the real overview response and contains the three stored values under their Markdown headings.',
      'Root cause shows the eval-specific empty state instead of the saved-analysis rows.',
    ],
  }),
}, async ({ actor, page }, testInfo) => {
  // 60 s setup plus five 60 s readiness phases: scanner detail, scanner tab,
  // download, eval detail, and eval tab.
  test.setTimeout(360_000);
  const { result: { project_id: projectId } } = await actor.api.post<{ result: { project_id: string } }>(
    '/tracer/project/', { name: `e2e-root-cause-${randomUUID()}`, trace_type: 'observe', model_type: 'GenerativeLLM' },
  );
  const analysis = {
    mechanism: `The agent checks stock after sending the confirmation (${randomUUID()}).`,
    suggested_change: `Wait for the stock check before confirming (${randomUUID()}).`,
    wrong_if: `Confirmations still go out early when the stock check comes first (${randomUUID()}).`,
  };
  const scanner = await actor.api.post<Seed>(ISSUE_SEED, {
    project_id: projectId, title: 'Confirmation before stock check', source: 'scanner', analysis,
  });
  const evaluation = await actor.api.post<Seed>(ISSUE_SEED, {
    project_id: projectId, title: 'Eval flagged the confirmation', source: 'eval',
  });
  await testInfo.attach('seeded-issues', {
    body: JSON.stringify({ projectId, scanner, evaluation }), contentType: 'application/json',
  });

  const conversationPosts: string[] = [];
  // Observe attempts, not successful responses. A warmed WebSocket is not a run.
  page.on('request', (request) => {
    const { pathname } = new URL(request.url());
    if (request.method() === 'POST' && pathname.endsWith(CONVERSATIONS_PATH)) {
      conversationPosts.push(pathname);
    }
  });

  await test.step('Scanner detail serves each stored field', async () => {
    const detail = await openIssue(page, scanner.cluster_id);
    expect(detail.description, 'scanner description').toBe(analysis.mechanism);
    expect(detail.fix_hypothesis, 'scanner fix hypothesis').toBe(analysis.suggested_change);
    expect(detail.falsifier, 'scanner falsifier').toBe(analysis.wrong_if);
  });

  const rootCause = page.getByRole('tab', { name: 'Root cause', exact: true });
  const rows = [
    ['Likely cause', analysis.mechanism],
    ['Suggested change', analysis.suggested_change],
    ['Wrong if', analysis.wrong_if],
  ] as const;
  await test.step('Root cause displays the stored scanner analysis', async () => {
    await rootCause.click({ timeout: UI_READY });
    for (const [label, value] of rows) {
      const heading = page.getByText(label, { exact: true });
      await expect(heading).toBeVisible({ timeout: UI_READY });
      // Each label shares a row with its value (StoredAnalysis in AnalyzeTab.jsx).
      await expect(heading.locator('..').getByText(value, { exact: true })).toBeVisible({ timeout: UI_READY });
    }
  });

  await test.step('Export Analysis downloads the saved values as Markdown', async () => {
    await page.getByRole('button', { name: 'Export', exact: true }).click({ timeout: UI_READY });
    const [download, overview] = await Promise.all([
      page.waitForEvent('download', { timeout: UI_READY }),
      page.waitForResponse((res) => {
        const url = new URL(res.url());
        return res.request().method() === 'GET' &&
          url.pathname.endsWith(`${detailPath(scanner.cluster_id)}overview/`) &&
          url.searchParams.get('rep_limit') === ANALYSIS_SAMPLE;
      }, { timeout: UI_READY }),
      page.getByRole('menuitem', { name: /^Analysis/ }).click({ timeout: UI_READY }),
    ]);
    expect(overview.ok(), 'the real export overview request succeeded').toBe(true);
    expect(download.suggestedFilename()).toBe(`error-feed-${scanner.cluster_id}-analysis.md`);
    const markdown = await readFile(await download.path(), 'utf8');
    await testInfo.attach('analysis-markdown', { body: markdown, contentType: 'text/markdown' });
    for (const [label, value] of rows) {
      expect(markdown).toContain(`## ${label}\n\n${value}`);
    }
  });

  await test.step('Eval detail serves no saved analysis', async () => {
    const detail = await openIssue(page, evaluation.cluster_id);
    expect(detail).toMatchObject({ description: null, fix_hypothesis: null, falsifier: null });
  });

  await test.step('Root cause explains why the eval issue has no analysis', async () => {
    await rootCause.click({ timeout: UI_READY });
    await expect(page.getByText(EVAL_EMPTY, { exact: true })).toBeVisible({ timeout: UI_READY });
    for (const [label] of rows) await expect(page.getByText(label, { exact: true })).toHaveCount(0);
  });

  await test.step('Reading and exporting analysis did not start a Falcon conversation', async () => {
    expect(conversationPosts).toEqual([]);
  });
});
