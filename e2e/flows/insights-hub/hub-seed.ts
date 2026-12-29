import type { Page, TestInfo } from '@playwright/test';
import { expect } from '@playwright/test';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';

// Navigation shared by the licensed browser journeys and recorded demo.
export const HUB = '/dashboard/insights';
export const topicsPath = (projectId: string) => `${HUB}/${projectId}/topics`;
export const topicPath = (projectId: string, lens: string, topicId: string) =>
  `${topicsPath(projectId)}/${lens}/${topicId}`;
export const changesPath = (projectId: string, explanationId?: string) =>
  `${HUB}/${projectId}/reports/why${explanationId ? `/${explanationId}` : ''}`;

const ui = expect.configure({ timeout: 60_000 });
export const insightsNav = (page: Page) =>
  page.getByRole('navigation').getByRole('link', { name: /^Insights/ });
export const insightsTabs = (page: Page) =>
  page.getByRole('navigation', { name: 'Insights tabs', exact: true });
// The third tab, at /reports, is named Insights as the hub is.
export const hubTab = (page: Page, name: 'Topics' | 'Ask' | 'Insights') =>
  insightsTabs(page).getByRole('button', { name, exact: true });
export const projectChanges = (page: Page) =>
  page.getByRole('link', { name: 'Project changes', exact: true });

/** Verify both the sidebar entry and selection of the active project. */
export async function openLicensedTopics(page: Page, projectId: string, projectName: string): Promise<void> {
  const nav = insightsNav(page);
  await ui(nav).toHaveAttribute('href', HUB);
  await expect(nav.getByText('Enterprise', { exact: true })).toHaveCount(0);
  await expect(page.getByRole('navigation').getByRole('link', { name: /^Topics\b/ })).toHaveCount(0);
  await nav.click();
  await ui(page).toHaveURL(url => url.pathname === `${HUB}/topics`);
  await ui(page.getByRole('heading', { level: 1, name: 'Insights', exact: true })).toBeVisible();
  const picker = page.getByRole('combobox', { name: 'Project', exact: true });
  await picker.click();
  await page.getByRole('option', { name: projectName, exact: true }).click();
  await ui(page).toHaveURL(url => url.pathname === topicsPath(projectId));
  await ui(picker).toHaveValue(projectName);
  await ui(hubTab(page, 'Topics')).toHaveAttribute('aria-pressed', 'true');
  await ui(hubTab(page, 'Ask')).toHaveAttribute('aria-pressed', 'false');
  await ui(hubTab(page, 'Insights')).toHaveAttribute('aria-pressed', 'false');
}

// tracer/urls.py; ProjectSerializer requires model_type (OBS-E2E-053 seeds the same body).
const PROJECTS = '/tracer/project/';

interface CreatedProject { result: { project_id: string; name: string } }
export interface Seeded { id: string; name: string }

/** An Observe project of the actor's own, created the way the UI's API does. */
export async function seedProject(actor: TestActor, probe: StateProbe, testInfo: TestInfo,
  label: string): Promise<Seeded> {
  const name = `e2e-${label}-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await actor.api.post<CreatedProject>(PROJECTS,
    { name, trace_type: 'observe', model_type: 'GenerativeLLM' });
  const id = created.result.project_id;
  const rows = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [name, actor.organizationId]);
  expect(rows).toEqual([{ id }]);
  return { id, name };
}

/** The method and path of every browser request under `prefix`. */
export function recordRequests(page: Page, prefix: string): string[] {
  const seen: string[] = [];
  page.on('request', request => {
    const { pathname } = new URL(request.url());
    if (pathname.startsWith(prefix)) seen.push(`${request.method()} ${pathname}`);
  });
  return seen;
}
