import { expect, type Page } from '@playwright/test';

export const topicsPath = (projectId: string) => `/dashboard/topics/${projectId}`;
export const topicPath = (projectId: string, lens: string, topicId: string) =>
  `${topicsPath(projectId)}/topic/${lens}/${topicId}`;
export const changesPath = (projectId: string, explanationId?: string) =>
  `${topicsPath(projectId)}/changes${explanationId ? `/${explanationId}` : ''}`;

// Use the same visible entry point for saved reports and live discovery.
// A query string may encode the selected lens, view, or report.
export async function openProjectTopics(page: Page, projectId: string, name: string) {
  const sidebar = page.getByRole('navigation').getByRole('link', { name: /^Topics\b/ });
  await expect(sidebar).toHaveAttribute('href', '/dashboard/topics');
  await sidebar.click();
  // Landing restores the last project, or the first available project.
  // Exercise the picker even when the fixture is already selected.
  const project = page.getByRole('combobox', { name: 'Project', exact: true });
  await project.click();
  await project.fill(name);
  await page.getByRole('option', { name, exact: true }).click();
  await expect(page).toHaveURL(url => url.pathname === topicsPath(projectId));
  await expect(project).toHaveValue(name);
  const views = page.getByRole('navigation', { name: 'Topics views' });
  await expect(views.getByRole('link', { name: 'Overview', exact: true }))
    .toHaveAttribute('aria-current', 'page');
  await expect(views.getByRole('link', { name: 'Map', exact: true })).toBeVisible();
  await expect(page.getByRole('navigation', { name: 'Insights tabs' })).toHaveCount(0);
}
