import { request } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import {
  UI_READY,
  TRACE_LIST_PATH,
  captureRequests,
  requestWindow,
  urlDateFilter,
  seedTwoDays,
  readRows,
  attachSeeded,
} from '../../lib/saved-view-dates';

// Pinned from frontend/src/components/custom-datepicker/DatePicker.jsx helperText strings.
const START_FUTURE_ERROR = "Start date can't be after today";
const END_FUTURE_ERROR = "End date can't be after today";

test('OBS-E2E-077: custom date picker refuses dates after today and applies a valid range ending today', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-077',
    area: 'observe',
    userGoal:
      'A developer opening the historical Custom date picker in Observe cannot select or type dates after today, gets clear validation feedback with Done disabled, and can apply a valid custom range ending today',
    steps: [
      'seed one trace today and one trace yesterday at noon so an Observe project auto-creates',
      'open the project trace list and open Custom range from the date filter menu',
      'verify tomorrow is disabled in the calendar grid',
      'type tomorrow into Start Date and verify the refusal message, cleared input, and disabled Done button',
      'type today into Start Date and tomorrow into End Date and verify the refusal message, cleared End Date, and disabled Done button',
      'type today for both Start Date and End Date, click Done, and verify the applied Custom range',
    ],
    backendChecks: [
      'both seeded traces have all their spans in ClickHouse spans (FINAL)',
      'no trace-list request is sent while future dates are refused',
      'applying the valid today-to-today custom range sends POST /tracer/trace/list_traces_of_session/ with the exact half-open today window, updates the URL primaryTraceDateFilter to Custom, and lists only the today trace (excluding yesterday)',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE (15s) + 4 * UI_READY browser steps + 60s headroom.
  test.setTimeout(4 * UI_READY + 75_000);
  page.setDefaultTimeout(UI_READY);

  const req = await request.newContext();
  try {
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const seeded = await test.step('seed a trace today and one yesterday at noon', () =>
      seedTwoDays(actor, probe, req, suffix));
    await attachSeeded(testInfo, seeded);

    const { todayRoot, yesterdayRoot } = seeded.names;
    const both = [todayRoot, yesterdayRoot].sort();
    const traceRequests = captureRequests(page, TRACE_LIST_PATH, seeded.projectId);

    // frontend/src/sections/projects/LLMTracing/LLMTracingView.jsx default date pill label.
    const datePill = page
      .getByRole('button', { name: /^Past (7D|30D|3M|6M|12M)$/ })
      .first();

    await test.step('open the Observe trace list', async () => {
      await page.goto(`/dashboard/observe/${seeded.projectId}/llm-tracing?tab=traces`, {
        waitUntil: 'domcontentloaded',
      });
      await expect(datePill).toBeVisible({ timeout: UI_READY });
      const state = { clicks: 0 };
      await expect
        .poll(() => readRows(page, 'trace_name', (r) => both.includes(r), state), {
          timeout: UI_READY,
        })
        .toEqual(both);
    }, { timeout: UI_READY });

    // Compute local dates inside the browser so the spec shares the app's timezone.
    const dates = await page.evaluate(() => {
      const pad = (n: number) => String(n).padStart(2, '0');
      const fmtYmd = (d: Date) =>
        `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
      const months = [
        'January', 'February', 'March', 'April', 'May', 'June',
        'July', 'August', 'September', 'October', 'November', 'December',
      ];
      const now = new Date();
      const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate());
      const tomorrowStart = new Date(
        now.getFullYear(),
        now.getMonth(),
        now.getDate() + 1,
      );
      return {
        todayYmd: fmtYmd(todayStart),
        tomorrowYmd: fmtYmd(tomorrowStart),
        tomorrowDay: String(tomorrowStart.getDate()),
        tomorrowMonthLabel: `${months[tomorrowStart.getMonth()]} ${tomorrowStart.getFullYear()}`,
        todayHalfOpenIso: [todayStart.toISOString(), tomorrowStart.toISOString()],
      };
    });

    const popover = page.locator('.MuiPopover-paper:visible').last();
    const startInput = popover.getByLabel('Start Date', { exact: true });
    const endInput = popover.getByLabel('End Date', { exact: true });
    const doneButton = popover.getByRole('button', { name: 'Done', exact: true });

    await test.step('open Custom range picker and confirm tomorrow is disabled on the calendar', async () => {
      await datePill.click();
      await page.getByRole('menuitem', { name: 'Custom range', exact: true }).click();
      await expect(startInput).toBeVisible({ timeout: UI_READY });
      await expect(endInput).toBeVisible({ timeout: UI_READY });

      // Innermost calendar box holding both the target month header and day buttons (Calender.jsx).
      const tomorrowCalendar = popover
        .locator('div')
        .filter({ has: page.getByText(dates.tomorrowMonthLabel, { exact: true }) })
        .filter({
          has: page.getByRole('button', { name: dates.tomorrowDay, exact: true }),
        })
        .last();
      await expect(tomorrowCalendar).toBeVisible({ timeout: UI_READY });
      await expect(
        tomorrowCalendar.getByRole('button', { name: dates.tomorrowDay, exact: true }),
      ).toBeDisabled({ timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('refuse typed future Start Date and End Date without firing a list request', async () => {
      traceRequests.length = 0;

      await startInput.fill(dates.tomorrowYmd);
      await expect(
        popover.getByText(START_FUTURE_ERROR, { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(startInput).toHaveValue('', { timeout: UI_READY });
      await expect(doneButton).toBeDisabled({ timeout: UI_READY });

      await startInput.fill(dates.todayYmd);
      await expect(startInput).toHaveValue(dates.todayYmd, { timeout: UI_READY });
      await endInput.fill(dates.tomorrowYmd);
      await expect(
        popover.getByText(END_FUTURE_ERROR, { exact: true }),
      ).toBeVisible({ timeout: UI_READY });
      await expect(endInput).toHaveValue('', { timeout: UI_READY });
      await expect(doneButton).toBeDisabled({ timeout: UI_READY });

      expect(traceRequests).toHaveLength(0);
    }, { timeout: UI_READY });

    await test.step('apply a valid custom range ending today and verify URL, API window, and grid rows', async () => {
      await startInput.fill(dates.todayYmd);
      await endInput.fill(dates.todayYmd);
      await expect(doneButton).toBeEnabled({ timeout: UI_READY });

      const listResponsePromise = page.waitForResponse(
        (res) =>
          res.request().method() === 'POST' &&
          new URL(res.url()).pathname === TRACE_LIST_PATH &&
          JSON.stringify(requestWindow(res.request())) ===
            JSON.stringify(dates.todayHalfOpenIso),
        { timeout: UI_READY },
      );

      await doneButton.click();
      const listResponse = await listResponsePromise;
      expect(listResponse.ok()).toBe(true);

      await expect(startInput).toHaveCount(0, { timeout: UI_READY });
      await expect
        .poll(() => urlDateFilter(page, 'primaryTraceDateFilter'), {
          timeout: UI_READY,
        })
        .toEqual({
          dateFilter: dates.todayHalfOpenIso,
          dateOption: 'Custom',
        });

      const state = { clicks: 0 };
      await expect
        .poll(() => readRows(page, 'trace_name', (r) => both.includes(r), state), {
          timeout: UI_READY,
        })
        .toEqual([todayRoot]);
    }, { timeout: UI_READY });
  } finally {
    await req.dispose();
  }
});
