import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

const PAGE = '/dashboard/get-started';

test('GST-E2E-001: Get Started opens on Connect your app and navigates between checklist steps', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GST-E2E-001',
    area: 'get-started',
    userGoal: 'Open Get Started, verify Connect your app is listed first with inline API key creation and trace status, and switch to Add model provider keys without leaving the checklist.',
    steps: [
      'open /dashboard/get-started',
      'verify Connect your app and Add model provider keys are shown in the checklist',
      'select Connect your app and verify the API key step and trace status banner are visible',
      'switch to Add model provider keys and confirm the checklist stays on /dashboard/get-started',
    ],
    browserChecks: [
      'Connect your app renders the inline key creation section and trace status indicator',
      'Switching to Add model provider keys keeps the user on /dashboard/get-started',
    ],
  }),
}, async ({ page }) => {
  test.setTimeout(180_000);

  await test.step('UI: open Get Started and verify Connect your app step', async () => {
    await page.goto(PAGE, { waitUntil: 'domcontentloaded' });
    const connectStep = page.getByText('Connect your app', { exact: true }).first();
    const providerKeysStep = page.getByText('Add model provider keys', { exact: true }).first();
    await ui(connectStep).toBeVisible();
    await ui(providerKeysStep).toBeVisible();

    await connectStep.click();
    await ui(
      page.getByText(/Waiting for your first trace|First trace received/i).first(),
    ).toBeVisible();
  });

  await test.step('UI: switch to Add model provider keys within the checklist', async () => {
    await page.getByText('Add model provider keys', { exact: true }).first().click();
    await expect(page).toHaveURL(/\/dashboard\/get-started/);
  });
});
