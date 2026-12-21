import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });

const PAGE = '/dashboard/get-started?tab=SetupObsabilityInApplication';

test('GST-E2E-002: Observability setup step exposes inline API key creation CTA', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GST-E2E-002',
    area: 'get-started',
    userGoal: 'Open the Get Started observability setup step and verify the inline API key creation entry point is reachable.',
    steps: [
      'open /dashboard/get-started?tab=SetupObsabilityInApplication',
      'verify the observability setup step renders the API key creation action or member guidance',
    ],
    browserChecks: [
      'The observability setup step renders Create API key (for admins) or admin guidance (for members)',
    ],
  }),
}, async ({ page }) => {
  test.setTimeout(180_000);

  await test.step('UI: open Get Started observability setup and verify API key CTA', async () => {
    await page.goto(PAGE, { waitUntil: 'domcontentloaded' });
    const keyCtaOrNotice = page
      .getByRole('button', { name: /Create API key/i })
      .or(page.getByText(/Ask an organization admin to create an API key/i))
      .first();
    await ui(keyCtaOrNotice).toBeVisible();
  });
});
