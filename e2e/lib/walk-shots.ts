import { mkdirSync } from 'node:fs';
import { join } from 'node:path';
import type { Page, TestInfo } from '@playwright/test';

// Screenshots a walk takes at each step. Always the step's own full-page shot,
// attached to the report, as before. With E2E_WALK_SHOTS_DIR set, the same
// state is also shot at fixed viewports and colour schemes, written to
// <dir>/<flow>/<step>-<viewport>-<theme>.png for a grader who reads only the
// pictures; the page's own viewport and scheme are put back afterwards, so the
// walk's next step runs as it would without them.
export interface ShotVariant { viewport: '1440' | '390'; theme: 'light' | 'dark' }

const SIZES = { '1440': { width: 1440, height: 900 }, '390': { width: 390, height: 844 } } as const;
export const FULL_SET: ShotVariant[] = [
  { viewport: '1440', theme: 'light' },
  { viewport: '390', theme: 'light' },
  { viewport: '1440', theme: 'dark' },
];
// Layout and the drawer's slide settle after a resize or a scheme change.
const SETTLE_MS = 700;

export async function walkShot(
  page: Page,
  testInfo: TestInfo,
  flow: string,
  step: string,
  variants: ShotVariant[] = FULL_SET,
  { reportName = step, colorScheme = 'light' as 'light' | 'dark', copy = false } = {},
) {
  const path = testInfo.outputPath(`${reportName}.png`);
  await page.screenshot({ path, fullPage: true });
  await testInfo.attach(reportName, { path, contentType: 'image/png' });
  const dir = process.env.E2E_WALK_SHOTS_DIR;
  if (!dir) return;
  const flowDir = join(dir, flow);
  mkdirSync(flowDir, { recursive: true });
  // `copy`: a self-contained page that leaves by itself (the sign-in callback
  // page's timed return) is shot from a copy of its HTML in a second tab,
  // without the timed return, so the walk's own tab is not held or resized.
  const target = copy ? await page.context().newPage() : page;
  if (copy) {
    const html = (await page.content()).replace(/<meta http-equiv="refresh"[^>]*>/i, '');
    await target.setContent(html, { waitUntil: 'load' });
  }
  const before = page.viewportSize();
  for (const variant of variants) {
    await target.setViewportSize(SIZES[variant.viewport]);
    await target.emulateMedia({ colorScheme: variant.theme });
    // A copy is a static page with nothing to settle, and the walk's own tab
    // is still on its timed return, so it is shot at once.
    await target.waitForTimeout(copy ? 100 : SETTLE_MS);
    await target.screenshot({ path: join(flowDir, `${step}-${variant.viewport}-${variant.theme}.png`), fullPage: true });
  }
  if (copy) {
    await target.close();
    return;
  }
  if (before) await page.setViewportSize(before);
  await page.emulateMedia({ colorScheme });
  await page.waitForTimeout(SETTLE_MS);
}
