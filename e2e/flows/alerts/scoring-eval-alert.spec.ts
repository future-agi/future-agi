import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { unlinkMonitorProject } from '../../lib/monitor-seed';

// Endpoints pinned off frontend/src/utils/axios.js (endpoints.project.*):
//   createEvalTemplateV2, createEvalTaskConfig, createMonitor.
const PROJECT_PATH = '/tracer/project/';
const EVAL_TEMPLATE_PATH = '/model-hub/eval-templates/create-v2/';
const EVAL_CONFIG_PATH = '/tracer/custom-eval-config/';
const MONITOR_PATH = '/tracer/user-alerts/';
// getMonitorList, the endpoint the alerts list reads (and filters by status).
const MONITOR_LIST_PATH = `${MONITOR_PATH}list_monitors/`;
// UserAlertMonitorLogWriteRequestSerializer: a fire, unresolved until a user resolves it.
const MONITOR_LOG_PATH = '/tracer/user-alert-logs/';

// The alerts list route (frontend/src/routes/sections/dashboard.jsx:1281). The
// list is org-wide and searchable by alert name (Actions.jsx:88 placeholder).
const ALERTS_URL = '/dashboard/alerts';

// Browser-side wait. Two name searches at UI_READY back to back can approach the
// 120s per-test default, so the test raises its own ceiling below.
const UI_READY = 60_000;

// Serializer-side messages the eval-alert validator returns
// (futureagi/tracer/serializers/monitor.py:100-123). A score eval measures the
// mean score, so a stored choice is rejected; a choices/pass-fail eval requires
// one.
const MSG_MUST_BE_EMPTY = 'must be empty for evals without predefined choices';
const MSG_REQUIRED = 'required for evals with predefined choices';

test(
  'ALERT-E2E-002: a scoring-eval alert measures the score while a labelled eval alerts on a chosen label',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'ALERT-E2E-002',
      area: 'alerts',
      userGoal:
        'A user sets up an alert on a scoring evaluation and it measures the score itself, while a labelled evaluation still alerts on a chosen label',
      steps: [
        'seed a scoring eval (with labels) and a choices eval on a new project',
        'create an alert on the scoring eval with no chosen label',
        'try to create an alert on the scoring eval with a label',
        'try to create an alert on the choices eval with no label',
        'create an alert on the choices eval with a valid label',
        'open the alerts list and read each alert’s Alert Type',
        'create four error-count alerts, two of them with an open fire, and leave one quiet and one fired alert with no project',
        'search the alerts list for them and read each alert’s Status',
        'link a project to both alerts without one and read their Status again',
      ],
      backendChecks: [
        'scoring-eval alert with no label is created (POST /tracer/user-alerts/ 201)',
        'scoring-eval alert with a label is rejected: must be empty for evals without predefined choices',
        'choices-eval alert with no label is rejected: required for evals with predefined choices',
        'choices-eval alert with a valid label is created',
        'PG tracer_useralertmonitor: the scoring monitor’s threshold_metric_value is NULL, the choices monitor’s is the label, both org-scoped',
        'alerts list shows the scoring alert’s Alert Type as the bare eval name and the choices alert’s as "name (label)"',
        'PG tracer_useralertmonitor: both unlinked alerts have project_id NULL, and an open fire stays on the fired one',
        'alerts list Status reads Needs a project for both alerts without a project, Healthy and Triggered for the linked ones',
        'GET /tracer/user-alerts/list_monitors/ reports needs_project for both alerts without a project; status=healthy returns only the linked quiet alert and status=triggered only the linked fired one',
        'after PATCH /tracer/user-alerts/<id>/ links a project, the quiet alert reads Healthy and the fired one Triggered, in the list and under each status filter',
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    // Only UI_READY waits, but four name searches (one per step) can reach
    // ~240s alongside seeding; give this test its own ceiling.
    test.setTimeout(330_000);

    const stamp = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const scoreEvalName = `e2e-eval-score-${stamp}`;
    const choiceEvalName = `e2e-eval-choice-${stamp}`;
    const scoreAlertName = `e2e-alert-score-${stamp}`;
    const choiceAlertName = `e2e-alert-choice-${stamp}`;
    const CHOICE_LABEL = 'frequently';

    const seeded = await test.step(
      'seed: a project with a scoring eval (labelled) and a choices eval',
      async () => {
        // ProjectSerializer requires model_type (futureagi/tracer/models/project.py).
        const project = await actor.api.post<{ result: { project_id: string } }>(
          PROJECT_PATH,
          {
            name: `e2e-alert-proj-${stamp}`,
            trace_type: 'observe',
            model_type: 'GenerativeLLM',
          },
        );
        const projectId = project.result.project_id;

        // create-v2 maps output_type -> config.output: 'percentage' -> "score",
        // 'deterministic' -> "choices"; choice_scores becomes the template's
        // choices list (futureagi/model_hub/views/separate_evals.py:2974-3037).
        // So the scoring template lands as output="score" WITH labels — the
        // exact TH-7788 shape.
        const mkTemplate = async (
          name: string,
          outputType: 'percentage' | 'deterministic',
        ) =>
          (
            await actor.api.post<{ result: { id: string } }>(EVAL_TEMPLATE_PATH, {
              name,
              eval_type: 'llm',
              instructions: 'Rate the response. {{input}}',
              model: 'turing_large',
              output_type: outputType,
              pass_threshold: 0.5,
              choice_scores:
                outputType === 'percentage'
                  ? { Complete: 1.0, Partial: 0.5, Incomplete: 0.0 }
                  : { never: 0.0, occasionally: 0.3, frequently: 0.7, always: 1.0 },
            })
          ).result.id;

        // CustomEvalConfigSerializer (futureagi/tracer/serializers/custom_eval_config.py).
        // The alert's Alert Type text is this config's name (get_metric_name).
        const mkConfig = async (templateId: string, name: string) =>
          (
            await actor.api.post<{ result: { id: string } }>(EVAL_CONFIG_PATH, {
              eval_template: templateId,
              name,
              project: projectId,
              config: {},
              mapping: {},
              filters: {},
              error_localizer: false,
            })
          ).result.id;

        const scoreTpl = await mkTemplate(scoreEvalName, 'percentage');
        const choiceTpl = await mkTemplate(choiceEvalName, 'deterministic');
        const scoreCfgId = await mkConfig(scoreTpl, scoreEvalName);
        const choiceCfgId = await mkConfig(choiceTpl, choiceEvalName);
        return { projectId, scoreCfgId, choiceCfgId };
      },
    );
    await testInfo.attach('seeded', {
      body: JSON.stringify({ ...seeded, scoreAlertName, choiceAlertName }),
      contentType: 'application/json',
    });

    // Wire body from UserAlertMonitorSerializer; values mirror a monitor created
    // through the UI (threshold_type "static", numeric critical<warning).
    const monitorBody = (name: string, metric: string, tmv?: string) => ({
      name,
      project: seeded.projectId,
      metric_type: 'evaluation_metrics',
      metric,
      threshold_type: 'static',
      threshold_operator: 'less_than',
      critical_threshold_value: 0.4,
      warning_threshold_value: 0.6,
      alert_frequency: 5,
      notification_emails: ['oncall@example.com'],
      filters: {},
      ...(tmv ? { threshold_metric_value: tmv } : {}),
    });

    await test.step('API: a scoring-eval alert is created with no chosen label', async () => {
      await actor.api.post(MONITOR_PATH, monitorBody(scoreAlertName, seeded.scoreCfgId));
    });

    await test.step('API: a scoring-eval alert with a label is rejected', async () => {
      await expect(
        actor.api.post(
          MONITOR_PATH,
          monitorBody(`${scoreAlertName}-bad`, seeded.scoreCfgId, 'Incomplete'),
        ),
      ).rejects.toThrow(new RegExp(MSG_MUST_BE_EMPTY));
    });

    await test.step('API: a choices-eval alert with no label is rejected', async () => {
      await expect(
        actor.api.post(
          MONITOR_PATH,
          monitorBody(`${choiceAlertName}-bad`, seeded.choiceCfgId),
        ),
      ).rejects.toThrow(new RegExp(MSG_REQUIRED));
    });

    await test.step('API: a choices-eval alert is created with a valid label', async () => {
      await actor.api.post(
        MONITOR_PATH,
        monitorBody(choiceAlertName, seeded.choiceCfgId, CHOICE_LABEL),
      );
    });

    await test.step('storage: the scoring monitor stores no choice, the choices monitor stores the label', async () => {
      const rows = await probe.pg<{
        name: string;
        threshold_metric_value: string | null;
      }>(
        `SELECT name, threshold_metric_value FROM tracer_useralertmonitor
         WHERE name IN ($1, $2) AND organization_id = $3 AND deleted = false
         ORDER BY name`,
        [choiceAlertName, scoreAlertName, actor.organizationId],
      );
      // ORDER BY name: 'e2e-alert-choice-…' sorts before 'e2e-alert-score-…'.
      expect(rows).toHaveLength(2);
      expect(rows[0].name).toBe(choiceAlertName);
      expect(rows[0].threshold_metric_value).toBe(CHOICE_LABEL);
      expect(rows[1].name).toBe(scoreAlertName);
      expect(rows[1].threshold_metric_value).toBeNull();
    });

    await test.step('UI: the alerts list shows the score alert bare and the choices alert suffixed', async () => {
      await page.goto(ALERTS_URL, { waitUntil: 'domcontentloaded' });
      await expect(page).toHaveURL(/\/dashboard\/alerts/, { timeout: UI_READY });

      const search = page.getByPlaceholder('Search').first();
      const alertTypeOf = (alertName: string) =>
        page
          .locator('.MuiDataGrid-row', {
            has: page.locator(`[data-alert-row-name="${alertName}"]`),
          })
          .locator('[data-field="metricType"]');

      await search.fill(scoreAlertName);
      await expect(
        page.locator(`[data-alert-row-name="${scoreAlertName}"]`),
      ).toBeVisible({ timeout: UI_READY });
      // Bare eval name, no " (label)" suffix — the TH-7788 display fix.
      await expect(alertTypeOf(scoreAlertName)).toHaveText(scoreEvalName, {
        timeout: UI_READY,
      });

      await search.fill(choiceAlertName);
      await expect(
        page.locator(`[data-alert-row-name="${choiceAlertName}"]`),
      ).toBeVisible({ timeout: UI_READY });
      await expect(alertTypeOf(choiceAlertName)).toHaveText(
        `${choiceEvalName} (${CHOICE_LABEL})`,
        { timeout: UI_READY },
      );
    });

    // A monitor without a project is never evaluated, so the list must not call
    // it healthy or triggered. The API requires a project, so the flow creates
    // these on one and then clears it inside the backend (lib/monitor-seed.ts).
    // One linked and one unlinked alert carry an open fire: without it, the
    // triggered filter would leave the unlinked alert out even on a backend
    // that ignores the project, and that check could not fail.
    const statusPrefix = `e2e-alert-status-${stamp}`;
    const statusAlerts = {
      linkedQuiet: `${statusPrefix}-linked-quiet`,
      linkedFired: `${statusPrefix}-linked-fired`,
      unlinkedQuiet: `${statusPrefix}-unlinked-quiet`,
      unlinkedFired: `${statusPrefix}-unlinked-fired`,
    };
    const statusIds = await test.step(
      'seed: four error-count alerts, two fired, two then left with no project',
      async () => {
        const ids: Record<string, string> = {};
        for (const [key, name] of Object.entries(statusAlerts)) {
          // Muted with an unreachable threshold, so the checker never fires them itself.
          await actor.api.post(MONITOR_PATH, {
            name,
            project: seeded.projectId,
            metric_type: 'count_of_errors',
            threshold_type: 'static',
            threshold_operator: 'greater_than',
            critical_threshold_value: 999999,
            alert_frequency: 60,
            is_mute: true,
            notification_emails: ['oncall@example.com'],
            filters: {},
          });
          const rows = await probe.pg<{ id: string }>(
            'SELECT id FROM tracer_useralertmonitor WHERE name = $1 AND organization_id = $2 AND deleted = false',
            [name, actor.organizationId],
          );
          expect(rows).toHaveLength(1);
          ids[key] = rows[0].id;
        }
        const windowEnd = new Date();
        const windowStart = new Date(windowEnd.getTime() - 3_600_000);
        for (const key of ['linkedFired', 'unlinkedFired']) {
          await actor.api.post(MONITOR_LOG_PATH, {
            alert: ids[key],
            type: 'critical',
            message: `${statusAlerts[key as keyof typeof statusAlerts]} open fire`,
            time_window_start: windowStart.toISOString(),
            time_window_end: windowEnd.toISOString(),
          });
        }
        for (const key of ['unlinkedQuiet', 'unlinkedFired']) {
          expect(
            unlinkMonitorProject({ monitorId: ids[key], organizationId: actor.organizationId }),
          ).toBe(1);
        }
        return ids;
      },
    );
    await testInfo.attach('seeded-status', {
      body: JSON.stringify({ statusAlerts, statusIds, projectId: seeded.projectId }),
      contentType: 'application/json',
    });

    await test.step('storage: the unlinked alerts have no project and the fires are open', async () => {
      const rows = await probe.pg<{ name: string; project_id: string | null; open_fires: number }>(
        `SELECT m.name, m.project_id::text AS project_id,
                (SELECT count(*)::int FROM tracer_useralertmonitorlog l
                  WHERE l.alert_id = m.id AND l.resolved = false) AS open_fires
           FROM tracer_useralertmonitor m
          WHERE m.name LIKE $1 AND m.organization_id = $2 AND m.deleted = false
          ORDER BY m.name`,
        [`${statusPrefix}-%`, actor.organizationId],
      );
      expect(rows).toEqual([
        { name: statusAlerts.linkedFired, project_id: seeded.projectId, open_fires: 1 },
        { name: statusAlerts.linkedQuiet, project_id: seeded.projectId, open_fires: 0 },
        { name: statusAlerts.unlinkedFired, project_id: null, open_fires: 1 },
        { name: statusAlerts.unlinkedQuiet, project_id: null, open_fires: 0 },
      ]);
    });

    // The list endpoint the UI reads, scoped to this flow's alerts by name.
    const listStatuses = async (status?: 'healthy' | 'triggered') => {
      const rows = await probe.apiList<{ name: string; status: string }>(MONITOR_LIST_PATH, {
        search_text: statusPrefix,
        ...(status ? { status } : {}),
      });
      return Object.fromEntries(rows.map((r) => [r.name, r.status]));
    };
    const statusCellOf = (alertName: string) =>
      page
        .locator('.MuiDataGrid-row', {
          has: page.locator(`[data-alert-row-name="${alertName}"]`),
        })
        .locator('[data-field="status"]');
    const search = page.getByPlaceholder('Search').first();

    await test.step('UI: the alerts list marks both alerts without a project as needing one', async () => {
      await search.fill(statusPrefix);
      await expect(page.locator(`[data-alert-row-name^="${statusPrefix}-"]`)).toHaveCount(4, {
        timeout: UI_READY,
      });
      await expect(statusCellOf(statusAlerts.unlinkedQuiet)).toHaveText('Needs a project', { timeout: UI_READY });
      await expect(statusCellOf(statusAlerts.unlinkedFired)).toHaveText('Needs a project', { timeout: UI_READY });
      await expect(statusCellOf(statusAlerts.linkedQuiet)).toHaveText('Healthy', { timeout: UI_READY });
      await expect(statusCellOf(statusAlerts.linkedFired)).toHaveText('Triggered', { timeout: UI_READY });
    }, { timeout: UI_READY });

    await test.step('API: the status filters leave out the alerts without a project', async () => {
      expect(await listStatuses()).toEqual({
        [statusAlerts.linkedQuiet]: 'healthy',
        [statusAlerts.linkedFired]: 'triggered',
        [statusAlerts.unlinkedQuiet]: 'needs_project',
        [statusAlerts.unlinkedFired]: 'needs_project',
      });
      expect(await listStatuses('healthy')).toEqual({ [statusAlerts.linkedQuiet]: 'healthy' });
      expect(await listStatuses('triggered')).toEqual({ [statusAlerts.linkedFired]: 'triggered' });
    });

    await test.step('API: linking a project gives both alerts their normal status back', async () => {
      for (const key of ['unlinkedQuiet', 'unlinkedFired']) {
        await actor.api.patch(`${MONITOR_PATH}${statusIds[key]}/`, { project: seeded.projectId });
      }
      expect(await listStatuses()).toEqual({
        [statusAlerts.linkedQuiet]: 'healthy',
        [statusAlerts.linkedFired]: 'triggered',
        [statusAlerts.unlinkedQuiet]: 'healthy',
        [statusAlerts.unlinkedFired]: 'triggered',
      });
      expect(await listStatuses('healthy')).toEqual({
        [statusAlerts.linkedQuiet]: 'healthy',
        [statusAlerts.unlinkedQuiet]: 'healthy',
      });
      expect(await listStatuses('triggered')).toEqual({
        [statusAlerts.linkedFired]: 'triggered',
        [statusAlerts.unlinkedFired]: 'triggered',
      });
    });

    await test.step('UI: once linked, the list shows Healthy and Triggered again', async () => {
      await page.reload({ waitUntil: 'domcontentloaded' });
      await search.fill(statusPrefix);
      await expect(page.locator(`[data-alert-row-name^="${statusPrefix}-"]`)).toHaveCount(4, {
        timeout: UI_READY,
      });
      await expect(statusCellOf(statusAlerts.unlinkedQuiet)).toHaveText('Healthy', { timeout: UI_READY });
      await expect(statusCellOf(statusAlerts.unlinkedFired)).toHaveText('Triggered', { timeout: UI_READY });
    }, { timeout: UI_READY });
  },
);
