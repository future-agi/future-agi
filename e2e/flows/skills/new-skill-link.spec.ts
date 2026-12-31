import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { fetchRoute } from '../../lib/backend-request';
import { flowAnnotation } from '../../lib/flow-meta';

// frontend/src/routes/paths.js: skills.new, console.chatWithSkill; model_hub/urls_skills_hub.py.
const LIBRARY = '/dashboard/skills';
const NEW_SKILL = `${LIBRARY}/new`;
const SKILLS = '/model-hub/skills/';
const CONSOLE_CHAT = '/dashboard/console/chat';
const RUN = 'Run in Omega Console';
const DESCRIPTION = 'Use when a synthetic refund request needs the new skill link flow.';
// README first-paint budget, not CDC: every write below is acknowledged before it is read.
const UI_READY = 60_000;

type Envelope<T> = { status: boolean; result: T };
type Draft = { base_version: number | null; revision: number };
type Published = { version: { number: number } };

const newSkillDialog = (page: Page) =>
  page.getByRole('dialog').filter({ has: page.getByRole('button', { name: 'Create skill', exact: true }) });

// The app's service worker answers /config.js itself after the first load, past the route below.
test.use({ serviceWorkers: 'block' });

/**
 * What an operator whose Omega Console opens skills sets, for this browser only: the switches the frontend
 * container writes to /config.js (frontend/docker-entrypoint.sh).
 */
async function turnOnRunInConsole(page: Page) {
  await page.route('**/config.js', async route => {
    const response = await fetchRoute(route);
    const flags = JSON.stringify({ VITE_OMEGA_CONSOLE: '1', VITE_OMEGA_CONSOLE_SKILLS: '1' });
    await route.fulfill({ response, body: `${await response.text()}\n`
      + `window.__FUTURE_AGI_CONFIG__ = Object.assign(window.__FUTURE_AGI_CONFIG__ || {}, ${flags});\n` });
  });
}

test('SKILLS-E2E-160: a developer creates a skill from the new skill link and opens it in Omega Console', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'SKILLS-E2E-160', area: 'skills',
    userGoal: 'A developer follows a link to create a skill, and once it is published runs it in Omega Console where the operator offers that',
    steps: [
      'sign in, open /dashboard/skills/new and see the New skill dialog over the library',
      'cancel, and be back at /dashboard/skills with no dialog',
      'open the link again, name the skill, create it and land in its editor',
      'publish it, open its row menu in the library and its page, and see no Run in Omega Console, which is off by default',
      'with Omega Console and its skills switch on for this browser, choose Run in Omega Console in the row menu and land on the Console page, which opens the Console on a chat with the skill',
      'see the same link on the skill page',
    ],
    backendChecks: [
      'cancelling creates no skill',
      'the created skill belongs to the actor organization, workspace and user',
      'the published version is version 1',
    ],
  }),
}, async ({ page, actor, probe }) => {
  test.setTimeout(420_000); // 6 stages × 60s + sign-in 60s.
  page.setDefaultTimeout(UI_READY);
  await page.setViewportSize({ width: 1440, height: 900 });
  const { id: userId } = await actor.api.get<{ id: string }>('/accounts/user-info/');
  const name = `e2e-skills160-${randomUUID().slice(0, 8)}`;
  const mine = () => probe.pg<{ id: string; organization_id: string; workspace_id: string; created_by_id: string }>(
    'SELECT id, organization_id, workspace_id, created_by_id FROM model_hub_hubskill WHERE name = $1 AND organization_id = $2',
    [name, actor.organizationId]);
  const runItem = page.getByRole('menuitem', { name: RUN, exact: true });
  const openRowMenu = async () => {
    await page.goto(LIBRARY, { waitUntil: 'domcontentloaded' });
    await page.getByRole('button', { name: `Actions for ${name}`, exact: true }).click();
    // The menu is open and the skill is published: Download is on.
    await expect(page.getByRole('menuitem', { name: 'Download', exact: true })).toBeEnabled({ timeout: UI_READY });
  };
  let id = '';

  await signInThroughPage(page, actor);

  await test.step('The link opens the New skill dialog, and Cancel returns to the library', async () => {
    await page.goto(NEW_SKILL, { waitUntil: 'domcontentloaded' });
    await expect(newSkillDialog(page)).toBeVisible({ timeout: UI_READY });
    await newSkillDialog(page).getByRole('textbox', { name: /^Name/ }).fill(name);
    await newSkillDialog(page).getByRole('button', { name: 'Cancel', exact: true }).click();
    await expect(page).toHaveURL(url => url.pathname === LIBRARY, { timeout: UI_READY });
    await expect(newSkillDialog(page)).toHaveCount(0);
    expect(await mine()).toEqual([]);
  }, { timeout: UI_READY });

  await test.step('Creating a skill from the link opens its editor', async () => {
    await page.goto(NEW_SKILL, { waitUntil: 'domcontentloaded' });
    const dialog = newSkillDialog(page);
    await dialog.getByRole('textbox', { name: /^Name/ }).fill(name);
    await dialog.getByRole('textbox', { name: /^Description/ }).fill(DESCRIPTION);
    await dialog.getByRole('button', { name: 'Create skill', exact: true }).click();
    await expect(page).toHaveURL(/\/dashboard\/skills\/[a-f0-9-]+\/edit$/, { timeout: UI_READY });
    id = new URL(page.url()).pathname.split('/')[3];
    expect(await mine()).toEqual([{
      id, organization_id: actor.organizationId, workspace_id: actor.workspaceId, created_by_id: userId,
    }]);
  }, { timeout: UI_READY });

  await test.step('Once published, it offers no run in the Console by default', async () => {
    // Leave the editor first, so that its autosave cannot move the draft's revision under this publish.
    await page.goto(LIBRARY, { waitUntil: 'domcontentloaded' });
    const draft = (await actor.api.get<Envelope<Draft>>(`${SKILLS}${id}/draft/`)).result;
    const published = await actor.api.post<Envelope<Published>>(`${SKILLS}${id}/draft/publish/`, {
      revision: draft.revision, note: '', labels: [], acknowledge_warnings: true,
    });
    expect(published.result.version.number).toBe(1);
    await openRowMenu();
    await expect(runItem).toHaveCount(0);
    await page.goto(`${LIBRARY}/${id}`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('link', { name: 'Edit latest v1', exact: true })).toBeVisible({ timeout: UI_READY });
    await expect(page.getByRole('link', { name: RUN, exact: true })).toHaveCount(0);
  }, { timeout: UI_READY });

  await turnOnRunInConsole(page);
  const inConsole = (url: URL) => url.pathname === CONSOLE_CHAT
    && url.searchParams.get('platformSkill') === id && url.searchParams.get('skillName') === name;

  await test.step('With the switch on, the row menu opens a Console chat with the skill', async () => {
    await openRowMenu();
    await runItem.click();
    await expect(page).toHaveURL(inConsole, { timeout: UI_READY });
    // This stack serves no Console, so only the address the page opens it at is checked.
    await expect(page.getByTestId('omega-embed-frame'))
      .toHaveAttribute('src', new RegExp(`#/chat\\?platformSkill=${id}&skillName=${name}$`), { timeout: UI_READY });
  }, { timeout: UI_READY });

  await test.step('The skill page has the same link', async () => {
    await page.goto(`${LIBRARY}/${id}`, { waitUntil: 'domcontentloaded' });
    await expect(page.getByRole('link', { name: RUN, exact: true }))
      .toHaveAttribute('href', `${CONSOLE_CHAT}?platformSkill=${id}&skillName=${name}`, { timeout: UI_READY });
  }, { timeout: UI_READY });
});
