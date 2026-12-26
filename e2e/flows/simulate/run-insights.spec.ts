import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/licensed-customer';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// API-level on purpose: this flow drives the run's Insights routes directly, with no screen in front of them.
// The licensed customer's org may use Insights (lib/licensed-customer.ts, e2e/stack/backend/settings_e2e.py).
// A report's prepare stage needs a managed model token the stack doesn't have, so a report cannot finish
// here (as in OBS-E2E-063): this flow proves the report is started and kept under the run, not what it says.
// The backend tests cover a finished report, the 500-call limit, the retention refusal and the Viewer refusals.
//
// Each run is seeded with ONE finished call, so the estimate's count is 1; what the flow does not show is
// that unfinished calls are left out of the count (a backend test does).
//
// Deliberate failures, at least one run per backend check (the annotation's checks 1 to 6); each run must fail on
// that check and no earlier one:
// 1. (check 1) the save: the saved setup comes back with another lens than the one sent.
// 2. (check 2) the estimate: it counts one call more than the run holds.
// 3. (check 3) the rows: the Postgres read looks the setup up under another name. This one changes the probe, not
//    the product: a product change that moves these rows is seen first by check 1 or the launch, which read them.
// 4. (check 4) the launch: it answers with the report's id where the setup's id is expected.
// 5. (check 4) the report: it is served with a status outside the four the view serves.
// 6. (check 5) the list: the run's list leaves the report out of the setup's latest run.
// 7. (check 6) separation: the report is found through another run's address.
// 8. (check 6) Observe: Observe's config route finds the run's setup (its lookup loses "not a run's").
// 9. (check 4) the start: the report's workflow is not started (tracer/views/insights.py _start raises before
//    start_insight_run): the report ends failed with an empty workflow_id.

// Routes, pinned from simulate/urls.py (the insights routes, tracer/views/run_insights.py), under /simulate/.
const insights = (run: string) => `/simulate/v3/test-executions/${run}/insights/`;
const configsRoute = (run: string) => `${insights(run)}configs/`;
const configRoute = (run: string, config: string) => `${configsRoute(run)}${config}/`;
const estimateRoute = (run: string) => `${insights(run)}estimate/`;
const runsRoute = (run: string) => `${insights(run)}runs/`;
const reportRoute = (run: string, report: string) => `${runsRoute(run)}${report}/`;
// Observe's own routes (tracer/urls.py insights/configs/ and insights/runs/<id>/), served under /tracer/.
const OBSERVE_CONFIGS = '/tracer/insights/configs/';
const observeConfig = (config: string) => `${OBSERVE_CONFIGS}${config}/`;
const observeReport = (report: string) => `/tracer/insights/runs/${report}/`;

// InsightRun.STATUS_CHOICES (tracer/models/insights.py): the statuses a report is served with.
const REPORT_STATUSES = ['pending', 'running', 'completed', 'failed'];
// tracer/services/run_insights.py MAX_CALLS: the most calls a report reads, served in the estimate.
const MAX_CALLS = 500;

// Wire bodies, from RunInsightConfigSerializer (name, lens, question; the rest optional) and the
// responses' serializers in tracer/views/run_insights.py, wrapped in {status, result} by success_response.
interface Envelope<T> { status: boolean; result: T }
interface Estimate { calls: number; max_calls: number; credit_limited: boolean }
interface RunSummary { id: string; status: string }
interface ConfigItem {
  id: string; name: string; unit: string; lens: string; question: string; sample_size: number;
  latest_run: RunSummary | null; runs?: RunSummary[];
}
interface ConfigList { configs: ConfigItem[] }
interface Started { run_id: string; config_id: string }
interface Report { id: string; config_id: string; status: string; unit: string; project_id: string }

test(
  'SIM-E2E-075: a person starts an Insights report over a finished run\'s calls and finds it kept under that run',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-075',
      area: 'simulate',
      userGoal:
        'API-level: no screen offers a run\'s Insights report yet, so the flow drives its routes and does not claim what a screen shows. A person with a finished run saves an Insights report setup over its calls, sees how many calls it would read, starts it, and finds the report kept under that run: listed on the run, found through its own address and no other run\'s, and never shown in Observe. The report\'s contents are not claimed: a report cannot finish on the E2E stack.',
      steps: [
        'seed two finished runs, each with one finished call (lib/simulate-seed.ts, seedHarnessEnvironment with a trial)',
        'save a report setup on the first run (configs/ POST)',
        'estimate the report (estimate/ POST)',
        'start the report from the saved setup (runs/ POST)',
        'read the run\'s saved reports (configs/ GET) and the report (runs/<id>/ GET)',
        'ask for the report through the second run\'s address, and for the report and its setup through Observe',
      ],
      backendChecks: [
        'the setup is saved with 200: unit calls, the minted name, the lens and question sent; the run\'s list holds it and nothing else',
        'the estimate answers 200: calls 1 (the one finished call seeded), max_calls 500',
        'Postgres: the minted config name has one row of unit calls whose test_execution_id is the first run\'s and the actor\'s organisation; the report row is of unit calls, of that config and of the first run',
        'the launch answers 200 with a run_id and the saved config\'s id; the report is served on the first run with unit calls and its config; its status is one the view serves and leaves pending within the async-job budget, and its row holds the started workflow\'s id',
        'the run\'s list shows the report as the setup\'s latest run',
        'separation: the second run\'s address finds neither the report nor the setup (404) and its list is empty; Observe\'s list does not find the first run\'s hidden project (404: Observe\'s project lookup leaves simulation projects out) and Observe finds neither the report nor the setup (404)',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // Two seedHarnessEnvironment ~60 s each (120), about 14 API calls and Postgres reads at up to 3 s
    // (45), the report leaving pending ASYNC_JOB 60, headroom 75.
    test.setTimeout(300_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const name = `e2e-sim63-${suffix}`;
    const question = `What do callers of e2e-sim63-${suffix} ask for?`;

    const first = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, trial: true,
    });
    const second = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, trial: true,
    });
    const runId = first.testExecutionId!;
    const otherRunId = second.testExecutionId!;
    const seededCalls = 1; // one finished trial per seeded run
    expect(runId).not.toBe(otherRunId);
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, name, runId, callId: first.callExecutionId, otherRunId, otherCallId: second.callExecutionId,
      organizationId: actor.organizationId,
    }) });

    const send = <T>(method: 'get' | 'post', path: string, data?: unknown, params?: Record<string, string>) =>
      actor.api.request<T>(method, params ? `${path}?${new URLSearchParams(params)}` : path, { data });

    // Check 1: save the setup (RunInsightConfigsView.post; the unit, sample and calls are the server's).
    const saved = await send<Envelope<ConfigItem>>('post', configsRoute(runId), {
      name, lens: 'custom', question,
    });
    await testInfo.attach('saved', { contentType: 'application/json', body: JSON.stringify(saved) });
    expect(saved.status).toBe(200);
    const configId = saved.body.result.id;
    expect(saved.body.result).toMatchObject({ name, unit: 'calls', lens: 'custom', question });
    const listedBefore = await send<Envelope<ConfigList>>('get', configsRoute(runId));
    expect(listedBefore.status).toBe(200);
    expect(listedBefore.body.result.configs.map(one => one.id)).toEqual([configId]);
    expect(listedBefore.body.result.configs[0].latest_run).toBeNull();

    // Check 2: the estimate counts the run's finished calls (RunInsightEstimateView.post, an empty body).
    const estimated = await send<Envelope<Estimate>>('post', estimateRoute(runId), {});
    await testInfo.attach('estimate', { contentType: 'application/json', body: JSON.stringify(estimated) });
    expect(estimated.status).toBe(200);
    expect(estimated.body.result).toMatchObject({ calls: seededCalls, max_calls: MAX_CALLS });

    // Check 3a: the setup's row (tracer_insight_config), anchored on the minted name.
    const configRows = await probe.pg<{ id: string; unit: string; test_execution_id: string; organization_id: string }>(
      `SELECT id::text, unit, test_execution_id::text, organization_id::text FROM tracer_insight_config
        WHERE name = $1 AND deleted = false`, [name]);
    expect(configRows).toEqual([{
      id: configId, unit: 'calls', test_execution_id: runId, organization_id: actor.organizationId,
    }]);

    // Check 4: start the report from the saved setup (RunInsightRunsView.post; the launch serializer takes
    // config_id or config). The report is kept under the run and its unit is calls.
    const launched = await send<Envelope<Started>>('post', runsRoute(runId), { config_id: configId });
    await testInfo.attach('launched', { contentType: 'application/json', body: JSON.stringify(launched) });
    expect(launched.status).toBe(200);
    const reportId = launched.body.result.run_id;
    expect(reportId).toMatch(/^[0-9a-f-]{36}$/);
    expect(launched.body.result.config_id).toBe(configId);

    // Check 3b: the report's row (tracer_insight_run).
    const reportRows = await probe.pg<{ id: string; unit: string; config_id: string; test_execution_id: string; project_id: string }>(
      `SELECT id::text, unit, config_id::text, test_execution_id::text, project_id::text FROM tracer_insight_run
        WHERE config_id = $1 AND deleted = false`, [configId]);
    expect(reportRows).toEqual([expect.objectContaining({
      id: reportId, unit: 'calls', config_id: configId, test_execution_id: runId,
    })]);
    const hiddenProjectId = reportRows[0].project_id;

    // The report is served on the run and leaves pending. Only that it was started is claimed: the statuses
    // are InsightRun.STATUS_CHOICES, and on this stack the report ends failed (no managed model token).
    let report: Report | undefined;
    await expect.poll(async () => {
      const read = await send<Envelope<Report>>('get', reportRoute(runId, reportId));
      expect(read.status).toBe(200);
      report = read.body.result;
      expect(REPORT_STATUSES).toContain(report.status);
      return report.status === 'pending' ? 'pending' : 'started';
    }, POLL.ASYNC_JOB).toBe('started');
    await testInfo.attach('report', { contentType: 'application/json', body: JSON.stringify(report) });
    expect(report).toMatchObject({ id: reportId, config_id: configId, unit: 'calls', project_id: hiddenProjectId });
    // Leaving pending is not enough: a report whose workflow never started is marked failed at once, with no
    // workflow id (tracer/views/insights.py _start). This one was started (InsightRun.workflow_id).
    const started = await probe.pg<{ workflow_id: string }>(
      'SELECT workflow_id FROM tracer_insight_run WHERE id = $1', [reportId]);
    expect(started).toHaveLength(1);
    expect(started[0].workflow_id).not.toBe('');

    // Check 5: the run's list shows the report as the setup's latest run.
    const listed = await send<Envelope<ConfigList>>('get', configsRoute(runId));
    expect(listed.status).toBe(200);
    expect(listed.body.result.configs.map(one => one.id)).toEqual([configId]);
    expect(listed.body.result.configs[0].latest_run?.id).toBe(reportId);
    const detail = await send<Envelope<ConfigItem>>('get', configRoute(runId, configId));
    expect(detail.status).toBe(200);
    expect(detail.body.result.runs?.map(one => one.id)).toEqual([reportId]);

    // Check 6: separation. The second run's address does not find the report or the setup, and its own
    // list is empty (run_reports and run_configs key on the run). Observe's list does not find the run's
    // hidden project at all (tracer/views/insights.py _project reads Project.objects, which leaves simulation
    // projects out: tracer/models/project.py), and Observe's routes do not find the setup or the report
    // (observe_config, observe_report).
    const throughOther = await send('get', reportRoute(otherRunId, reportId));
    expect(throughOther.status).toBe(404);
    expect((await send('get', configRoute(otherRunId, configId))).status).toBe(404);
    const otherList = await send<Envelope<ConfigList>>('get', configsRoute(otherRunId));
    expect(otherList.status).toBe(200);
    expect(otherList.body.result.configs).toEqual([]);
    const observeList = await send('get', OBSERVE_CONFIGS, undefined, { project_id: hiddenProjectId });
    expect(observeList.status).toBe(404);
    expect((await send('get', observeReport(reportId))).status).toBe(404);
    expect((await send('get', observeConfig(configId))).status).toBe(404);
    // An unknown run is 404 as well, so the 404 above is the report's absence, not a wrong route.
    expect((await send('get', reportRoute(randomUUID(), reportId))).status).toBe(404);
  },
);
