import { request } from '@playwright/test';
import type { Response } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/licensed-page-sign-in';
import { sendTrace } from '../../lib/otlp';
import type { OtlpStatus } from '../../lib/otlp';
import { E2E } from '../../lib/env';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';

// What this flow needs from the stack, and where each piece comes from:
// - lib/licensed-page-sign-in.ts: the browser starts signed out and the actor signs in through the
//   page; the actor's email starts with e2e-licensed-, so the test image allows Insights for its org
//   (e2e/stack/backend/settings_e2e.py E2E_LICENSED_FEATURES).
// - WHY_EXPLAINER "on" in the backend and worker env (e2e/stack/docker-compose.e2e.yml) and in the
//   standalone app env (docker-compose.standalone-e2e.yml): with it off, POST /tracer/why/explanations/
//   answers 404 (tracer/views/why.py why_gated) and the dialog shows why-save-error.
// - VITE_WHY_EXPLAINER, VITE_INSIGHTS_HUB and VITE_TOPICS_TAB "on" in the frontend container env
//   (e2e-ci.yml job env -> docker-compose.e2e.yml / docker-compose.standalone-e2e.yml ->
//   frontend/docker-entrypoint.sh writing config.js; whyExplainerFlag.js configuredSetting reads it).
//   The Why pages also need the hub flag (whyExplainerFlag.js isWhyExplainerEnabled).
// No LLM, CDC or new service: the run reads ClickHouse and Postgres only. Nothing is stubbed.
//
// What it does not claim: cause attribution, release markers, marking a change as expected, or
// alerts. The seeded project has no prompt, model, tool span, release marker or eval config, so no
// collector lane has an event to name (tracer/services/why/collectors/*), and the verdict is the
// no-cause one.

// README's browser first-paint ceiling, not the default 10-second expect budget.
const UI_READY = 60_000;
const ui = expect.configure({ timeout: UI_READY });
// A change explanation's workflow reaching a terminal status. Spec-local, as no shared POLL budget
// waits on it: futureagi/tfc/temporal/why/client.py (RUN_TIMEOUT comment) says each stage makes a
// few ClickHouse reads capped at 20 s, so a run takes minutes, over workflows.py STAGES. Spec-local
// budgets have precedent in flows/dashboards/derived-metric.spec.ts (VALUE_FINAL, ALERT_RECORDED).
// The first managed run measures snapshot_at - created_at (attached below); narrow this if it is
// far below 180 s.
const WHY_RUN = { timeout: 180_000, intervals: [2_000, 5_000] };

// frontend/src/routes/paths.js insightsHub.root, .whyList and .why.
const HUB = '/dashboard/insights';
const whyListPath = (projectId: string) => `${HUB}/${projectId}/reports/why`;
const whyPath = (projectId: string, explanationId: string) => `${HUB}/${projectId}/reports/why/${explanationId}`;
// src/hooks/useCapabilities.js reads this once the app has a session (as
// harness/licensed-page-sign-in.spec.ts waits for it); tfc/capabilities/views.py CapabilitiesView is
// IsAuthenticated, so no read before the sign-in answers 200.
const CAPABILITIES = '/api/capabilities/';
// why/whyList.js fetchExplanations (GET, params project_id) and startExplanation (POST);
// futureagi/tracer/views/why.py WhyExplanationsView.get/.post.
const EXPLANATIONS = '/tracer/why/explanations/';
// why/whyApi.js fetchExplanation; tracer/views/why.py WhyExplanationDetailView.get. Anchored, so the
// list read and /expected/ never match.
const EXPLANATION_READ = /^\/tracer\/why\/explanations\/([0-9a-f-]{36})\/$/;
// why/WhyPage.jsx REFUSED_READS: refusals the page shows instead of polling on, so the detail wait
// ends on one and the assertions quote its status instead of timing out.
const REFUSED = new Set([402, 403, 404]);
// The browser's own reads only: useCapabilities.js, whyList.js and whyApi.js all call through
// src/utils/axios.js, whose baseURL is HOST_API, the backend at E2E.apiUrl on the stack. Origin
// matched as flows/insights-hub/hub.spec.ts and report-findings.spec.ts browserRead do.
const fromApi = (url: URL) => url.origin === new URL(E2E.apiUrl).origin;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

// layouts/dashboard/config-navigation.jsx: the sidebar's hub item ("Insights", path insightsHub.root),
// carrying capability-gate/EnterpriseMark.jsx ("Enterprise") only on a confirmed denial of both hub
// features. Locator as flows/insights-hub/hub.spec.ts openHubFromNav.
const NAV_ITEM = /^Insights/;
const ENTERPRISE = 'Enterprise';
// insights-hub/PickProject.jsx ProjectCards: the h2 and the <ul aria-label="Projects">; each card is
// a link named by aria-label={project.name}.
const PICK_TITLE = 'Pick a project';
const PROJECTS = 'Projects';
// insights-hub/HubFrame.jsx: the tab row (role="navigation", aria-label "Insights tabs");
// components/observe-tabs/FixedTab.jsx names an allowed tab by its label alone.
const TAB_ROW = 'Insights tabs';
const REPORTS_TAB = 'Reports';
// projects/Insights/ReportRail.jsx: the rail is <nav aria-label="Reports">, expanded at >= 1440 px
// (InsightsView.jsx RAIL_FITS_WIDTH). The template is scoped to it because why-template repeats in
// New report (WhyReportsEntry.jsx WhyTemplateOption) and in Ask (WhyAskEntry.jsx).
const RAIL = 'Reports';
// why/WhyReportsEntry.jsx WHY_TEMPLATE_TITLE (WhyTemplateRow, a link named by its text).
const WHY_TEMPLATE = 'Why did a number change?';
// why/WhyListPage.jsx PAGE_TITLE (Frame's h2), and the empty state's SaveButton label.
const LIST_TITLE = 'What changed this week';
const EXPLAIN_A_NUMBER = 'Explain a number';
// why/WhySaveDialog.jsx: ModalWrapper title and actionBtnTitle; the TextField select labels. A MUI
// select's accessible name is its label followed by its value (as flows/evals/cohort-sampling.spec.ts
// reads "Project" and "Pick:"), so the comboboxes are matched by the label's start. The dialog is
// found by its title text; its accessible name also holds the Close button's label (ModalWrapper.jsx).
const DIALOG_TITLE = 'Save explanation';
const SAVE = 'Save';
const MEASURE = /^Measure/;
const WINDOW = /^Window/;
// why/whyList.js START_METRICS[0] and START_WINDOWS[0]. The dialog starts on 14 days
// (DEFAULT_WINDOW_DAYS), so a pick that never reaches the request sends 14. The window's value in
// the dialog is not asserted: check 2's window length, against the separate WINDOW_MS, reads the pick.
const ERROR_RATE = 'Error rate';
const LAST_7_DAYS = 'Last 7 days';
// why/WhySaveDialog.jsx submit: the success toast. It hides after 6 s (components/snackbar/styles.js
// SNACKBAR_AUTO_HIDE_MS, snackbar-provider.jsx), so it is read straight after the POST answers.
// The dialog's error Alert (why-save-error) is not asserted absent: the dialog lives only in
// WhyListPage, which unmounts when Save navigates to the explanation page (a sibling route,
// routes/sections/dashboard.jsx), so that count is always 0. A failed or empty start shows no toast
// and does not navigate (WhySaveDialog.jsx submit), and the 200, toast and URL checks below fail first.
const STARTED = 'Explanation started';
// The wire body, from why/whyList.js startBody: {project_id, metric: {type: system_metric, id},
// start, end, bucket: hour}, with end the next whole hour and start end - days * 24 h. The body
// names no compare, so the serializer's default auto applies and the view stores none
// (tracer/views/why.py WhyExplanationRequestSerializer, WhyExplanationsView.post).
const METRIC = { type: 'system_metric', id: 'error_rate' };
const BUCKET = 'hour';
const HOUR_MS = 3_600_000;
const WINDOW_MS = 604_800_000; // 7 * 24 * HOUR_MS: "Last 7 days".
// tracer/views/why.py WhyExplanationsView.post answers {id, status} of the row it created, whose status
// is the model default until the workflow moves it (tracer/models/why.py WhyExplanation.status).
const STARTED_STATUS = 'pending';
// tfc/temporal/why/client.py workflow_id_for; tracer/views/why.py _start saves it on the row.
const WORKFLOW_PREFIX = 'why-explanation-';
// Terminal statuses of tracer/models/why.py WhyExplanation.STATUS_CHOICES.
const TERMINAL = /^(completed|failed)$/;

// Predicted from the code for this seed, to be confirmed on the first managed run; a different
// title or verdict there means the plan goes back for approval.
// - The question: tracer/services/why/explanations.py METRIC_NAMES labels error_rate "error rate";
//   series.py unit_of gives "%"; why/whyApi.js questionOf writes "Why did <label> rise from <before>
//   to <after>?" with formatPair(0, 100, "%") = ["0%", "100%"].
const QUESTION = 'Why did error rate rise from 0% to 100%?';
// - The change: 6 hourly points at 0 then 6 at 100 (hourly_aggregate_states.py
//   ERROR_RATE_MERGE_EXPRESSION, the share of ERROR spans), one break (change_points.py), so
//   segments[0].mean is 0 and onset.delta is 100.
const BEFORE_LEVEL = 0;
const STEP = 100;
// - The verdict: no lane has an event for this seed, so explain.py decides "unknown"
//   (UNKNOWN), headlines it "Not sure yet" (_verdict) and gives no family; Hero.jsx shows the
//   headline unchanged (whyApi.js headlineOf and causeHeadline rewrite only cause rows).
const VERDICT_KIND = 'unknown';
const HEADLINE = 'Not sure yet';
// why/Hero.jsx: <section aria-label="The answer"> holds the one h3, the headline.
const ANSWER = 'The answer';
// why/WhyPage.jsx Frame: the first crumb, aria-label `Back to ${origin.label}`; a page opened from
// Save has no location.state.from, so the origin is REPORTS_ORIGIN.
const BACK = 'Back to Reports';
// why/WhyReportsEntry.jsx WhyRailSection: <section aria-labelledby="why-rail-title"> titled
// "Change explanations", its "Open list" link (aria-label below) and a why-rail-row per row.
const RAIL_SECTION = 'Change explanations';
const OPEN_LIST = 'Open list of change explanations';
const RAIL_ROW = 'why-rail-row';
// why/WhyListPage.jsx ExplanationCard (why-list-row) inside Group `why-group-${group}`;
// whyList.js GROUP.MOVED is "moved": a completed row whose family is not noise
// (groupExplanations). Unexplained changes use another test id (why-unexplained-card).
const LIST_ROW = 'why-list-row';
const MOVED_GROUP = 'why-group-moved';

// The seed: one trace an hour, planted already aged because the harness has no clock control
// (precedent flows/dashboards/derived-metric.spec.ts, which ages spans about an hour). Each sits
// mid-hour, so its hour is unambiguous. Only closed hours are read (explanations.py), and an hour
// with no spans has no point (series.py build), so the series is these 12 points.
const BEFORE_HOURS = [14, 13, 12, 11, 10, 9];
const AFTER_HOURS = [8, 7, 6, 5, 4, 3];
const SEED = [
  ...BEFORE_HOURS.map(hoursAgo => ({ hoursAgo, errored: false })),
  ...AFTER_HOURS.map(hoursAgo => ({ hoursAgo, errored: true })),
];
const MID_HOUR_MS = 30 * 60_000;
const SPAN_NS = 50_000_000n; // lib/otlp.ts's default span length, 50 ms.
// OTLP STATUS_CODE_ERROR; fi-collector/exporter/clickhouse25exporter/converter.go maps it to "ERROR",
// the status the error rate counts. Omitted, lib/otlp.ts sends code 1 (OK).
const ERRORED: OtlpStatus = { code: 2 };
// The newest seeded trace starts at least 2.5 h before now.
const MIN_AGE_MS = 2 * HOUR_MS;

type Envelope<T> = { status: boolean; result: T };
type Capabilities = { features: Record<string, { allowed: boolean; reason_code: string | null }> };
type SpanRow = { id: string; project_id: string; at_ms: string; status: string };
type StartBody = { project_id: string; metric: { type: string; id: string }; start: string; end: string; bucket: string };
type Started = { id: string; status: string };
type RunRow = { status: string; stage: string; progress: { step?: number; steps?: number } | null;
  error: string; created_at: string; updated_at: string };
type ExplanationRow = { id: string; status: string; error: string; organization_id: string;
  created_by: string | null; workflow_id: string; metric: string | null; bucket: string | null;
  created_at: string; snapshot_at: string | null; run_seconds: number | null };
type Snapshot = { change?: { is_noise?: boolean; segments?: { mean?: number }[]; onset?: { delta?: number } | null };
  verdict?: { kind?: string; headline?: string }; family?: string | null };
type Detail = { id: string; status: string; result?: Snapshot };
type ListRow = { id: string; status: string };

/** The start of the UTC hour `ms` falls in, as ISO text. */
const hourOf = (ms: number) => new Date(Math.floor(ms / HOUR_MS) * HOUR_MS).toISOString();

/**
 * A wait armed ahead of the action that answers it. The no-op catch only stops an earlier failure
 * from also surfacing as an unhandled rejection when the page closes; awaiting it still throws.
 */
function armed<T>(wait: Promise<T>): Promise<T> {
  wait.catch(() => undefined);
  return wait;
}

test.use({ viewport: { width: 1600, height: 1100 } }); // the reports rail shows expanded at >= 1440 (InsightsView.jsx RAIL_FITS_WIDTH)

test('INSIGHTSHUB-E2E-022: start a change explanation of the error rate from the hub\'s Reports, follow its run to the answer, and find it in the list', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'INSIGHTSHUB-E2E-022', area: 'insights-hub',
    userGoal: 'Ask why a project\'s error rate changed. From the Insights hub\'s Reports, start a change explanation of the error rate over the last 7 days, follow its run to the finished answer, and find it saved in the project\'s list of change explanations.',
    steps: [
      'Send 12 traces through the collector into a minted project, one per hour from 14 to 3 hours ago. The 6 older traces are OK; in the 6 newer ones, both spans are in error.',
      'Sign in through the sign-in page.',
      'Open Insights from the sidebar and pick the project on the pick page.',
      'Open the Reports tab, then "Why did a number change?" in the reports rail.',
      'On the empty list of change explanations, choose "Explain a number".',
      'In "Save explanation", choose Error rate and Last 7 days, then Save.',
      'Wait on the explanation page until the run finishes, then read the question and the answer.',
      'Go "Back to Reports", read the rail\'s "Change explanations", and open the list.',
    ],
    backendChecks: [
      'ClickHouse spans FINAL holds the 24 seeded spans under one project, across 12 distinct hours, the newest at least 2 hours old',
      'Save sends POST /tracer/why/explanations/ for the project with metric {type: system_metric, id: error_rate}, bucket: hour and a window of exactly 7 days ending on a whole hour. It answers 200 with an explanation id and status pending',
      'PG tracer_why_explanation holds exactly one live row for the project with that id, in the actor\'s org, created by the actor (accounts_user.email), workflow id why-explanation-<id>, and request metric error_rate with hour buckets. The row reaches status completed with an empty error',
      'The page reads the explanation through GET /tracer/why/explanations/<id>/ (200, completed). The snapshot\'s change is not noise, starts at 0 (segments[0].mean) and steps up 100 points (onset.delta). Its verdict has kind unknown and headline Not sure yet, and its family is null. The page shows that question, and the answer\'s h3 reads exactly "Not sure yet"',
      'The list read the page makes after "Back to Reports" (GET /tracer/why/explanations/?project_id=) returns exactly that explanation, completed',
    ],
    browserChecks: [
      'the sidebar\'s Insights link points to /dashboard/insights and has no Enterprise mark, asserted only after the browser\'s own GET /api/capabilities/ answers 200 with insights allowed',
      'the project\'s card on the pick page opens its Topics tab, and the tab row\'s Reports opens the reports rail',
      '"Why did a number change?" in the rail opens /dashboard/insights/:id/reports/why, titled "What changed this week", with "Explain a number"',
      'Save in "Save explanation" shows the toast "Explanation started" and opens /dashboard/insights/:id/reports/why/<id>',
      'the finished page\'s h2 reads exactly "Why did error rate rise from 0% to 100%?", and "The answer" region\'s h3 reads exactly "Not sure yet"',
      '"Back to Reports" shows exactly one why-rail-row under "Change explanations", linking to the explanation; "Open list of change explanations" shows exactly one why-list-row on the page, inside why-group-moved, with the same href',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // SPAN_VISIBLE 15 s + WHY_RUN 180 s + eleven UI_READY 660 s (sign-in with its capabilities wait,
  // counted twice, then sidebar, project card, Reports tab, rail template, dialog fill, Save,
  // finished page, Back to Reports, Open list) + 45 s for the 12 seed sends, the PG reads and
  // headroom = 900 s. Check 4's detail-read wait is armed at Save and runs alongside the PG poll,
  // so it adds nothing.
  test.setTimeout(900_000);
  page.setDefaultTimeout(UI_READY);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-why-${suffix}`;
  // The current hour's start; every seeded trace is placed relative to it.
  const top = Math.floor(Date.now() / HOUR_MS) * HOUR_MS;
  const seededHours = SEED.map(({ hoursAgo }) => hourOf(top - hoursAgo * HOUR_MS));
  const spanIds: string[] = [];
  const traceIds: string[] = [];

  await test.step('seed: 12 hourly traces into a minted project, the newer 6 in error', async () => {
    const req = await request.newContext();
    try {
      for (const { hoursAgo, errored } of SEED) {
        const start = BigInt(top - hoursAgo * HOUR_MS + MID_HOUR_MS) * 1_000_000n;
        const trace = await sendTrace(req, { collectorUrl: E2E.collectorUrl, apiKey: actor.apiKey,
          secretKey: actor.secretKey, projectName, resourceAttributes: { project_type: 'observe' },
          startTimeUnixNano: start, endTimeUnixNano: start + SPAN_NS,
          rootStatus: errored ? ERRORED : undefined, childStatus: errored ? ERRORED : undefined });
        spanIds.push(...trace.spanIds);
        traceIds.push(trace.traceId);
      }
    } finally {
      await req.dispose();
      // In finally, so a send that throws partway still leaves the ids sent before it in the report.
      await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
        projectName, organizationId: actor.organizationId, workspaceId: actor.workspaceId, actorEmail: actor.email,
        traceIds, spanIds, okHours: seededHours.slice(0, BEFORE_HOURS.length),
        errorHours: seededHours.slice(BEFORE_HOURS.length),
      }) });
    }
  });

  const projectId = await test.step('backend check 1: ClickHouse holds the 24 spans under one project, in 12 hours, the newest at least 2 hours old', async () => {
    const idsLiteral = spanIds.map(id => `'${id}'`).join(','); // harness-generated 16-hex ids, not request input
    let rows: SpanRow[] = [];
    try {
      // spans columns: tracer/services/clickhouse/v2/schema/002_spans_v2.sql (start_time is
      // DateTime64(6, 'UTC')). status is attached only: it is check 4's input.
      await expect.poll(async () => {
        rows = await probe.ch<SpanRow>(
          `SELECT id, toString(project_id) AS project_id,
             toString(toUnixTimestamp64Milli(start_time)) AS at_ms, status
           FROM spans FINAL WHERE id IN (${idsLiteral})`);
        return rows.map(row => row.id).sort();
      }, POLL.SPAN_VISIBLE).toEqual([...spanIds].sort());
    } finally {
      await testInfo.attach('spans', { contentType: 'application/json', body: JSON.stringify(rows) });
    }
    const projectIds = [...new Set(rows.map(row => row.project_id))];
    expect(projectIds).toHaveLength(1);
    expect([...new Set(rows.map(row => hourOf(Number(row.at_ms))))].sort()).toEqual([...seededHours].sort());
    const newest = Math.max(...rows.map(row => Number(row.at_ms)));
    expect(Date.now() - newest).toBeGreaterThanOrEqual(MIN_AGE_MS);
    await testInfo.attach('project', { contentType: 'application/json',
      body: JSON.stringify({ projectId: projectIds[0], projectName, organizationId: actor.organizationId }) });
    return projectIds[0];
  });

  await test.step('UI: sign in through the sign-in page', async () => {
    // The read the app makes once signed in, armed before the sign-in because the dashboard makes it
    // as it first loads (as harness/licensed-page-sign-in.spec.ts arms it). Matched on GET and 200,
    // not on the body, so a licence refusal (200, allowed: false) is quoted below.
    // Two UI_READY for this wait and for the step: it spans the sign-in (signInThroughPage's own
    // UI_READY) and the dashboard's first load, which makes the read. README "UI_READY" makes each
    // one action's budget; harness/licensed-page-sign-in.spec.ts and
    // flows/simulate/run-ask-ticked-calls.spec.ts give their sign-in 2 * UI_READY the same way.
    const capabilities = armed(page.waitForResponse(r => {
      const url = new URL(r.url());
      return fromApi(url) && url.pathname === CAPABILITIES && r.request().method() === 'GET' && r.status() === 200;
    }, { timeout: 2 * UI_READY }));
    await signInThroughPage(page, actor);
    // Where sign-in lands (lib/page-sign-in.ts; flows/simulate/run-ask-ticked-calls.spec.ts).
    await ui(page).toHaveURL(/\/dashboard\//);
    const read = await (await capabilities).json() as Capabilities;
    await testInfo.attach('capabilities-read', { contentType: 'application/json', body: JSON.stringify(read.features) });
    expect(read.features.insights).toMatchObject({ allowed: true, reason_code: null });
  }, { timeout: 2 * UI_READY });

  await test.step('UI: the sidebar\'s Insights, with no Enterprise mark, opens the pick page', async () => {
    // Scoped to the nav landmarks, so a link in page content that starts with "Insights" cannot
    // match. Asserted after the capabilities read above: the mark shows only on a confirmed denial,
    // so before that read it would be absent for the wrong reason.
    const item = page.getByRole('navigation').getByRole('link', { name: NAV_ITEM });
    await ui(item).toHaveAttribute('href', HUB);
    await expect(item.getByText(ENTERPRISE, { exact: true })).toHaveCount(0);
    await item.click();
    await ui(page.getByRole('heading', { name: PICK_TITLE, exact: true })).toBeVisible();
  }, { timeout: UI_READY });

  await test.step('UI: the project\'s card opens its Topics tab', async () => {
    await page.getByRole('list', { name: PROJECTS, exact: true })
      .getByRole('link', { name: projectName, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/topics$`));
  }, { timeout: UI_READY });

  const rail = page.getByRole('navigation', { name: RAIL, exact: true });

  await test.step('UI: the tab row\'s Reports opens the reports rail', async () => {
    await page.getByRole('navigation', { name: TAB_ROW, exact: true })
      .getByRole('button', { name: REPORTS_TAB, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/reports(\\?|$)`));
    await ui(rail).toBeVisible();
  }, { timeout: UI_READY });

  await test.step('UI: "Why did a number change?" in the rail opens the empty list of change explanations', async () => {
    await rail.getByRole('link', { name: WHY_TEMPLATE, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${whyListPath(projectId)}$`));
    await ui(page.getByRole('heading', { level: 2, name: LIST_TITLE, exact: true })).toBeVisible();
    await ui(page.getByRole('button', { name: EXPLAIN_A_NUMBER, exact: true })).toBeVisible();
  }, { timeout: UI_READY });

  const dialog = page.getByRole('dialog').filter({ has: page.getByText(DIALOG_TITLE, { exact: true }) });

  await test.step('UI: "Explain a number" opens "Save explanation"; choose Error rate and Last 7 days', async () => {
    await page.getByRole('button', { name: EXPLAIN_A_NUMBER, exact: true }).click();
    await ui(dialog).toBeVisible();
    const measure = dialog.getByRole('combobox', { name: MEASURE });
    await measure.click();
    // The options render in the select's own popover, outside the dialog.
    await page.getByRole('option', { name: ERROR_RATE, exact: true }).click();
    await ui(measure).toHaveText(ERROR_RATE);
    const windowPicker = dialog.getByRole('combobox', { name: WINDOW });
    await windowPicker.click();
    await page.getByRole('option', { name: LAST_7_DAYS, exact: true }).click();
  }, { timeout: UI_READY });

  const { explanationId, finished } = await test.step('UI + API: Save starts the explanation and opens its page (backend check 2)', async () => {
    const posted = armed(page.waitForResponse(r => {
      const url = new URL(r.url());
      return r.request().method() === 'POST' && fromApi(url) && url.pathname === EXPLANATIONS;
    }, { timeout: UI_READY }));
    // Check 4's read, armed now: the page polls the explanation every 2 s while it is pending or
    // running and stops once it completes (whyApi.js POLL_MS, pollInterval), so the read that carries
    // "completed" is the last one it makes. It is matched on any explanation id; the id is checked
    // against the POST's own once it is in, so the match cannot race the POST's body being read.
    const finished = armed(page.waitForResponse(async (r: Response) => {
      const url = new URL(r.url());
      if (r.request().method() !== 'GET' || !fromApi(url) || !EXPLANATION_READ.test(url.pathname)) return false;
      if (REFUSED.has(r.status())) return true;
      if (r.status() !== 200) return false;
      try {
        return ((await r.json()) as Envelope<Detail>).result?.status === 'completed';
      } catch {
        return false;
      }
    }, { timeout: WHY_RUN.timeout + UI_READY }));

    await dialog.getByRole('button', { name: SAVE, exact: true }).click();
    const response = await posted;
    // A refused start is quoted with its reason (the switch-off 404, a 402 or a 403), not its
    // status alone.
    const raw = await response.text();
    if (response.status() !== 200) {
      await testInfo.attach('start-refused', { contentType: 'text/plain', body: raw });
    }
    expect(response.status()).toBe(200);
    // Straight after the response, before any other wait: the toast hides after 6 s.
    await ui(page.getByText(STARTED, { exact: true })).toBeVisible();
    const sent = response.request().postDataJSON() as StartBody;
    const body = JSON.parse(raw) as Envelope<Started>;
    await testInfo.attach('start', { contentType: 'application/json',
      body: JSON.stringify({ request: sent, status: response.status(), body }) });
    expect(sent).toEqual({ project_id: projectId, metric: METRIC, start: expect.any(String),
      end: expect.any(String), bucket: BUCKET });
    expect(Date.parse(sent.end) - Date.parse(sent.start)).toBe(WINDOW_MS);
    expect(Date.parse(sent.end) % HOUR_MS).toBe(0);
    expect(body.result).toEqual({ id: expect.stringMatching(UUID), status: STARTED_STATUS });
    await ui(page).toHaveURL(new RegExp(`${whyPath(projectId, body.result.id)}$`));
    await testInfo.attach('explanation', { contentType: 'application/json',
      body: JSON.stringify({ explanationId: body.result.id, projectId }) });
    return { explanationId: body.result.id, finished };
  }, { timeout: UI_READY });

  await test.step('backend check 3: PG holds the one explanation, run to completed, by the actor in its org', async () => {
    // Polled to a terminal status first, so a run that failed is attached with its error before the
    // assertion says so. Each read also takes the run's stage and progress (explanations.py _begin
    // sets stage, _keep sets progress {step, steps}, and both touch updated_at) and created_at; the
    // last read is attached however the poll ends, so a run still pending or running when WHY_RUN
    // runs out shows how far it got and how long it had.
    let lastRead: { at: string; rows: RunRow[] } = { at: '', rows: [] };
    try {
      await expect.poll(async () => {
        const rows = await probe.pg<RunRow>(
          `SELECT status, stage, progress, error, created_at::text AS created_at, updated_at::text AS updated_at
           FROM tracer_why_explanation WHERE id = $1 AND project_id = $2`,
          [explanationId, projectId]);
        lastRead = { at: new Date().toISOString(), rows };
        return rows.map(row => row.status).join(',');
      }, WHY_RUN).toMatch(TERMINAL);
    } finally {
      await testInfo.attach('pg-explanation-run', { contentType: 'application/json', body: JSON.stringify(lastRead) });
    }
    // tracer/models/why.py WhyExplanation (db_table tracer_why_explanation; request holds the
    // metric and the window with its bucket, explanations.py request_for); BaseModel's deleted.
    const rows = await probe.pg<ExplanationRow>(
      `SELECT e.id::text AS id, e.status, e.error, e.organization_id::text AS organization_id,
         u.email AS created_by, e.workflow_id, e.request #>> '{metric,id}' AS metric,
         e.request #>> '{window,bucket}' AS bucket, e.created_at::text AS created_at,
         e.snapshot_at::text AS snapshot_at,
         EXTRACT(EPOCH FROM (e.snapshot_at - e.created_at))::float8 AS run_seconds
       FROM tracer_why_explanation e LEFT JOIN accounts_user u ON u.id = e.created_by_id
       WHERE e.project_id = $1 AND e.deleted = false ORDER BY e.created_at`,
      [projectId]);
    await testInfo.attach('pg-explanation', { contentType: 'application/json', body: JSON.stringify(rows) });
    expect(rows.map(row => ({ id: row.id, organization_id: row.organization_id, created_by: row.created_by,
      workflow_id: row.workflow_id, metric: row.metric, bucket: row.bucket, status: row.status, error: row.error })))
      .toEqual([{ id: explanationId, organization_id: actor.organizationId, created_by: actor.email,
        workflow_id: `${WORKFLOW_PREFIX}${explanationId}`, metric: METRIC.id, bucket: BUCKET,
        status: 'completed', error: '' }]);
  });

  await test.step('UI + API: the finished page reads the explanation and shows the question and the answer (backend check 4)', async () => {
    const response = await finished;
    const readId = EXPLANATION_READ.exec(new URL(response.url()).pathname)?.[1];
    // A refusal's body may not be JSON; its status is then what the assertion below quotes.
    const body = (await response.json().catch(() => ({}))) as { result?: Detail };
    const snapshot = body.result?.result;
    await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify({
      httpStatus: response.status(), id: readId, status: body.result?.status,
      change: snapshot?.change, verdict: snapshot?.verdict, family: snapshot?.family }) });
    // The API side first, so a wrong change or verdict is quoted here and not as a heading not found.
    expect(response.status()).toBe(200);
    expect({ id: readId, status: body.result?.status }).toEqual({ id: explanationId, status: 'completed' });
    expect({
      isNoise: snapshot?.change?.is_noise,
      before: snapshot?.change?.segments?.[0]?.mean,
      step: snapshot?.change?.onset?.delta,
      kind: snapshot?.verdict?.kind,
      headline: snapshot?.verdict?.headline,
      family: snapshot?.family,
    }).toEqual({ isNoise: false, before: BEFORE_LEVEL, step: STEP, kind: VERDICT_KIND, headline: HEADLINE, family: null });
    await ui(page.getByRole('heading', { level: 2, name: QUESTION, exact: true })).toBeVisible();
    // toHaveText, not a name match: a wrong headline is quoted rather than reported as not found.
    await ui(page.getByRole('region', { name: ANSWER, exact: true }).getByRole('heading', { level: 3 }))
      .toHaveText(HEADLINE);
    await testInfo.attach('explanation-page', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: UI_READY });

  const railSection = rail.getByRole('region', { name: RAIL_SECTION, exact: true });

  await test.step('UI + API: "Back to Reports" reads the list again, and the rail lists the explanation (backend check 5)', async () => {
    // The GET comes from the rail's list query mounting on Reports (WhyReportsEntry.jsx
    // WhyRailSection); the explanation page does not hold that query. Exactly the list path with
    // this project, so the detail reads (whyApi.js fetchExplanation) never match.
    const listed = armed(page.waitForResponse(r => {
      const url = new URL(r.url());
      return r.request().method() === 'GET' && fromApi(url) && url.pathname === EXPLANATIONS
        && url.searchParams.get('project_id') === projectId;
    }, { timeout: UI_READY }));
    await page.getByRole('link', { name: BACK, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${HUB}/${projectId}/reports(\\?|$)`));
    const response = await listed;
    const body = (await response.json().catch(() => ({}))) as { result?: { explanations?: ListRow[] } };
    await testInfo.attach('list', { contentType: 'application/json',
      body: JSON.stringify({ httpStatus: response.status(), body }) });
    // The API side first, so a second row is quoted here and not as a row count.
    expect(response.status()).toBe(200);
    expect(body.result?.explanations?.map(row => ({ id: String(row.id), status: row.status })))
      .toEqual([{ id: explanationId, status: 'completed' }]);
    const railRows = railSection.getByTestId(RAIL_ROW);
    await ui(railRows).toHaveCount(1);
    await ui(railRows).toHaveAttribute('href', whyPath(projectId, explanationId));
  }, { timeout: UI_READY });

  await test.step('UI: "Open list of change explanations" shows it under "Moved your numbers"', async () => {
    await railSection.getByRole('link', { name: OPEN_LIST, exact: true }).click();
    await ui(page).toHaveURL(new RegExp(`${whyListPath(projectId)}$`));
    const listRows = page.getByTestId(LIST_ROW);
    await ui(listRows).toHaveCount(1);
    await ui(listRows).toHaveAttribute('href', whyPath(projectId, explanationId));
    await ui(page.getByTestId(MOVED_GROUP).getByTestId(LIST_ROW)).toHaveCount(1);
    await testInfo.attach('list-page', { body: await page.screenshot(), contentType: 'image/png' });
  }, { timeout: UI_READY });
});
