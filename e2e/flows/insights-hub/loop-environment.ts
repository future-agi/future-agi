import type { Page } from '@playwright/test';
import type { StateProbe } from '../../lib/state-probe';
import { onTopic, ui, type LoopProject } from './loop-steps';

// Close the loop's way through an environment, which INSIGHTSHUB-E2E-027 and -028 share: the topic's cases
// in Simulate's Add scenarios, and what the store holds of them.
//
// Copy pinned from frontend/src/sections/simulate/environments/evidence: reviewCopy.ts (OBSERVE_COPY),
// importCopy.ts and ObservePicker.tsx; the banner from workspace/ReturnToTopicBanner.tsx.

/**
 * In the environment the topic's cases were handed to: they are listed alone and picked, one press drafts
 * them, and the banner leads back to the topic.
 */
export async function sendCases(page: Page, loop: LoopProject, environmentId: string, cases: number): Promise<void> {
  await ui(page).toHaveURL((url) => url.pathname === `/dashboard/simulate/environments/${environmentId}`
    && url.searchParams.get('tab') === 'scenarios' && url.searchParams.get('kind') === 'session');
  const panel = page.getByTestId('observe-panel');
  const boxes = panel.getByRole('checkbox', { name: /^Pick session / });
  await ui(boxes).toHaveCount(cases);
  for (const box of await boxes.all()) await ui(box).toBeChecked();
  await ui(panel.getByTestId('observe-count')).toContainText(`from the topic “${loop.topicName}”`);
  await page.getByRole('button', { name: `Continue with ${cases} sessions`, exact: true }).click();
  await page.getByRole('button', { name: `Create ${cases} drafts`, exact: true }).click();
  // The drawer covers the page: closing it leaves the drafting on, as it says.
  const progress = page.getByTestId('drafting-progress');
  await ui(progress.getByText('Drafting goes on if you close this.', { exact: false })).toBeVisible();
  await progress.getByRole('button', { name: 'Close', exact: true }).click();
  await ui(progress).toBeHidden();
  await backToTopic(page, loop);
}

/** The banner of an environment opened from the topic: back to its page, with no step open. */
export async function backToTopic(page: Page, loop: LoopProject): Promise<void> {
  await page.getByTestId('return-to-topic-banner').getByRole('button', { name: 'Back to topic', exact: true }).click();
  await onTopic(page, loop);
}

export interface ImportRow { id: string; environment_id: string; topic_id: string | null; source_kind: string;
  /** "<session id> <status>" of each case, sorted. */
  cases: string[] }

/** What was handed over from the project, with the topic each import is kept with (loop.py TOPIC_KEY). */
export async function importsOf(probe: StateProbe, projectId: string): Promise<ImportRow[]> {
  const rows = await probe.pg<ImportRow>(
    `SELECT i.id::text AS id, i.environment_id::text AS environment_id, i.selection->'topic'->>'topic_id' AS topic_id,
            i.source_kind, ARRAY(SELECT c.source_id || ' ' || c.status FROM simulate_evidence_import_case c
              WHERE c.evidence_import_id = i.id AND c.deleted = false) AS cases
       FROM simulate_evidence_import i WHERE i.project_id = $1 AND i.deleted = false ORDER BY i.created_at`, [projectId]);
  // Sorted here, not in SQL: a database collation can order these strings differently.
  return rows.map((row) => ({ ...row, cases: [...row.cases].sort() }));
}

/** The environment's saved suite, which a run takes: each scenario with the session it was drafted from. */
export const suiteOf = (probe: StateProbe, environmentId: string) =>
  probe.pg<{ scenario_key: string; source_id: string | null }>(
    `SELECT m.scenario_key, c.source_id FROM simulate_hosted_harness_job e
       JOIN simulate_harness_suite_member m ON m.suite_version_id = e.suite_version_id AND m.deleted = false
       LEFT JOIN simulate_evidence_import i ON i.environment_id = e.id AND i.deleted = false
       LEFT JOIN simulate_evidence_import_case c ON c.evidence_import_id = i.id AND c.scenario_key = m.scenario_key
      WHERE e.id = $1`, [environmentId]);
