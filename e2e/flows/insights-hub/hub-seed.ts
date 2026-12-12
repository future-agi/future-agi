import type { Page, TestInfo } from '@playwright/test';
import { expect } from '@playwright/test';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';

// Shared by the standalone Topics journeys and the live Topics demo.

export const TOPICS = '/dashboard/topics';
const ui = expect.configure({ timeout: 60_000 });

export const topicsNav = (page: Page) =>
  page.getByRole('navigation').getByRole('link', { name: /^Topics/ });

export const topicsView = (page: Page, name: 'Overview' | 'Map' | 'Changes') =>
  page.getByRole('navigation', { name: 'Topics views', exact: true })
    .getByRole('link', { name, exact: true });

/** Landing selects the last project or the first available one. Use the
 * visible picker so neither the project order nor worker history matters. */
export async function openLicensedTopics(page: Page, projectId: string, projectName: string): Promise<void> {
  const nav = topicsNav(page);
  await ui(nav).toHaveAttribute('href', TOPICS);
  await expect(nav.getByText('Enterprise', { exact: true })).toHaveCount(0);
  await nav.click();
  const picker = page.getByRole('combobox', { name: 'Project', exact: true });
  await picker.click();
  await picker.fill(projectName);
  await page.getByRole('option', { name: projectName, exact: true }).click();
  await ui(page).toHaveURL(url => url.pathname === `${TOPICS}/${projectId}`);
  await ui(picker).toHaveValue(projectName);
  await ui(topicsView(page, 'Overview')).toHaveAttribute('aria-current', 'page');
  await ui(page.getByRole('navigation', { name: 'Insights tabs' })).toHaveCount(0);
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
