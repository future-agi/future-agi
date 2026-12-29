import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// API-level on purpose: GET /simulate/api/harness-environments/{id}/ omits harness-managed rows from
// evaluations.selected (selected_eval_configs(..., mapping_only=True)), so no UI screen lists a
// harness-managed column to edit. This flow pins the read surface (editable: false vs true) and the
// 409 harness_result_column lock across both edit routes and run-test reparenting, alongside a
// person-added unmapped evaluation on the same run test staying editable through both edit routes.
//
// Deliberate failures, one run per check, perturbing the input side only; each must fail on that check
// and no earlier one:
// 1. Check 1: look up a person-added unmapped eval in place of harnessId -> editable reads true, not false.
// 2. Check 2: send the edit/reparent mutations to userId instead of harnessId -> answers 200, not 409
//    harness_result_column, and Postgres mutates.
// 3. Check 3: send the rename to harnessId instead of userId -> answers 409, not 200, and Postgres name
//    stays unchanged.

// Routes, pinned from futureagi/simulate/urls.py and futureagi/simulate/views/harness_environment.py.
const runTestRoute = (runTest: string) => `/simulate/run-tests/${runTest}/`;
const runEvalConfigs = (runTest: string) => `${runTestRoute(runTest)}eval-configs/`;
const updateRunEvalConfig = (runTest: string, evalConfig: string) =>
  `${runEvalConfigs(runTest)}${evalConfig}/update/`;
const environmentDetail = (env: string) => `/simulate/api/harness-environments/${env}/`;
const editEnvironmentEval = (env: string, evalConfig: string) =>
  `${environmentDetail(env)}evaluations/${evalConfig}/`;
const TEMPLATES = '/model-hub/eval-templates/';

interface CreatedTemplate { result: { id: string } }
interface EvalConfigItem {
  id: string;
  name: string;
  editable: boolean;
  mapping: Record<string, string>;
  config: Record<string, unknown>;
  model: string | null;
}
interface AddedEvalConfigs { created_eval_configs: EvalConfigItem[] }
interface RunTestDetail { id: string; simulate_eval_configs_detail: EvalConfigItem[] }
interface EnvironmentDetail { evaluations: { selected: { id: string; name: string; editable: boolean }[] } }
interface UpdateEvalResponse { message: string; eval_config_id: string; run_test_id: string }
interface Refused { code: string; detail: string }
interface EvalConfigRow {
  id: string;
  name: string;
  model: string | null;
  mapping: string;
  config: string;
  run_test_id: string;
  harness_managed: boolean;
}

test(
  'SIM-E2E-108: harness-managed eval columns report editable false and refuse edits with 409 while person-added unmapped evals stay editable',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-108',
      area: 'simulate',
      userGoal:
        'On a hosted harness environment, a harness-managed result column reports editable false and is refused with 409 harness_result_column across edit and reparent routes without mutating Postgres, while a person-added unmapped eval on the same run test stays editable through both edit routes. API-level: GET /simulate/api/harness-environments/{id}/ omits harness_managed=true rows from evaluations.selected, so no UI screen lists a harness-managed column.',
      steps: [
        'seed Environment A with one harness-managed result column bound via _get_or_create_harness_eval_config and Environment B as a reparent target',
        'create an agent eval template through create-v2 and attach it unmapped to Environment A\'s run test',
        'read the run test detail, environment detail, and Postgres simulate_eval_config rows before edits',
        'attempt to edit the harness-managed column via the run-test update route and environment edit route, and attempt to reparent it onto Environment B via PATCH run-tests',
        'edit the person-added unmapped evaluation through both the run-test update route and the environment edit route, then re-read Postgres',
      ],
      backendChecks: [
        'GET /simulate/run-tests/{runTestA}/ lists harnessId with editable false and userId with editable true; GET /simulate/api/harness-environments/{envA}/ omits harnessId from evaluations.selected',
        'POST .../eval-configs/{harnessId}/update/, PATCH .../evaluations/{harnessId}/, and PATCH /simulate/run-tests/{runTestB}/ (eval_config_ids) each return 409 with code harness_result_column and the exact refusal detail, leaving the Postgres simulate_eval_config row (name, model, mapping, config, run_test_id, harness_managed=true) unchanged',
        'POST .../eval-configs/{userId}/update/ (run false) and PATCH .../evaluations/{userId}/ each return 200 (with editable true on PATCH) and persist the updated config and name in Postgres with harness_managed=false and mapping={}',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // 2x seedHarnessEnvironment (~120 s) + ~12 sync API/PG reads (~15 s) + 45 s headroom.
    test.setTimeout(180_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const harnessName = `e2e-sim108-h-${suffix}`;
    const userTpl = `e2e-sim108-u-${suffix}`;
    const renamed = `e2e-sim108-r-${suffix}`;
    const inputKey = `e2e_input_${suffix.replace(/-/g, '_')}`;

    // Step 1: seed Environment A (with a real _get_or_create_harness_eval_config column) and Environment B.
    const envA = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
      harnessManagedEval: { name: harnessName },
    });
    const envB = seedHarnessEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      refunds: 1,
      lookups: 0,
    });
    const runTestA = envA.runTestId!;
    const runTestB = envB.runTestId!;
    const harnessId = envA.harnessManagedEvalConfigId!;

    // Step 2: create an agent eval template and attach it unmapped onto Environment A's run test.
    const templateId = (await actor.api.post<CreatedTemplate>(`${TEMPLATES}create-v2/`, {
      name: userTpl,
      eval_type: 'agent',
      mode: 'quick',
      output_type: 'deterministic',
      pass_threshold: 0.5,
      choice_scores: { Yes: 1, No: 0 },
      model: 'gpt-4o',
      instructions: `Reply with {"result": "Yes", "explanation": "checked {{${inputKey}}}"}`,
      check_internet: false,
      error_localizer_enabled: false,
    })).result.id;
    const added = await actor.api.post<AddedEvalConfigs>(runEvalConfigs(runTestA), {
      evaluations_config: [{
        template_id: templateId,
        name: userTpl,
        model: 'gpt-4o-mini',
        config: { run_config: { agent_mode: 'quick', check_internet: false } },
      }],
    });
    const userId = added.created_eval_configs[0].id;
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        suffix,
        envA: envA.environmentId,
        envB: envB.environmentId,
        runTestA,
        runTestB,
        harnessId,
        userId,
        harnessName,
        userTpl,
      }),
    });

    const readConfigRow = async (id: string) => {
      const rows = await probe.pg<EvalConfigRow>(
        `SELECT id::text, name, model, mapping::text AS mapping, config::text AS config,
                run_test_id::text, harness_managed
           FROM simulate_eval_config
          WHERE id = $1`,
        [id],
      );
      expect(rows).toHaveLength(1);
      return rows[0];
    };

    // Step 3: baseline Postgres snapshots before any edits.
    const harnessBefore = await readConfigRow(harnessId);
    const userBefore = await readConfigRow(userId);
    expect(harnessBefore).toMatchObject({
      id: harnessId,
      name: harnessName,
      mapping: '{}',
      run_test_id: runTestA,
      harness_managed: true,
    });
    expect(userBefore).toMatchObject({
      id: userId,
      name: userTpl,
      mapping: '{}',
      run_test_id: runTestA,
      harness_managed: false,
    });

    // Check 1: read surface reports editable=false on harnessId, editable=true on userId,
    // and omits harnessId from evaluations.selected.
    const runTestDetail = await actor.api.get<RunTestDetail>(runTestRoute(runTestA));
    const configsById = new Map(runTestDetail.simulate_eval_configs_detail.map((item) => [item.id, item]));
    expect(configsById.get(harnessId)).toMatchObject({
      id: harnessId,
      name: harnessName,
      editable: false,
      mapping: {},
    });
    expect(configsById.get(userId)).toMatchObject({
      id: userId,
      name: userTpl,
      editable: true,
      mapping: {},
    });
    const envDetail = await actor.api.get<EnvironmentDetail>(environmentDetail(envA.environmentId));
    expect(envDetail.evaluations.selected).toEqual([]);

    // Check 2: all three mutations against harnessId return 409 harness_result_column and write nothing.
    const expectedDetail = `${harnessName} is set by the harness and can't be edited here.`;

    const refusedRunUpdate = await actor.api.request<Refused>(
      'post',
      updateRunEvalConfig(runTestA, harnessId),
      { data: { name: renamed, run: false } },
    );
    expect(refusedRunUpdate.status).toBe(409);
    expect(refusedRunUpdate.body).toMatchObject({
      code: 'harness_result_column',
      detail: expectedDetail,
    });

    const refusedEnvEdit = await actor.api.request<Refused>(
      'patch',
      editEnvironmentEval(envA.environmentId, harnessId),
      { data: { name: renamed } },
    );
    expect(refusedEnvEdit.status).toBe(409);
    expect(refusedEnvEdit.body).toMatchObject({
      code: 'harness_result_column',
      detail: expectedDetail,
    });

    const refusedReparent = await actor.api.request<Refused>(
      'patch',
      runTestRoute(runTestB),
      { data: { eval_config_ids: [harnessId] } },
    );
    expect(refusedReparent.status).toBe(409);
    expect(refusedReparent.body).toMatchObject({
      code: 'harness_result_column',
      detail: expectedDetail,
    });

    expect(await readConfigRow(harnessId)).toEqual(harnessBefore);

    // Check 3: person-added unmapped eval stays editable through both edit routes and persists in Postgres.
    const updatedViaRun = await actor.api.request<UpdateEvalResponse>(
      'post',
      updateRunEvalConfig(runTestA, userId),
      {
        data: {
          config: { run_config: { agent_mode: 'deep', check_internet: true } },
          run: false,
        },
      },
    );
    expect(updatedViaRun.status).toBe(200);
    expect(updatedViaRun.body).toMatchObject({
      eval_config_id: userId,
      run_test_id: runTestA,
    });

    const updatedViaEnv = await actor.api.request<EvalConfigItem>(
      'patch',
      editEnvironmentEval(envA.environmentId, userId),
      { data: { name: renamed } },
    );
    expect(updatedViaEnv.status).toBe(200);
    expect(updatedViaEnv.body).toMatchObject({
      id: userId,
      name: renamed,
      editable: true,
      mapping: {},
    });

    const userAfter = await readConfigRow(userId);
    expect(userAfter).toMatchObject({
      id: userId,
      name: renamed,
      mapping: '{}',
      run_test_id: runTestA,
      harness_managed: false,
    });
    expect(JSON.parse(userAfter.config)).toMatchObject({
      run_config: { agent_mode: 'deep', check_internet: true },
    });
    expect(await readConfigRow(harnessId)).toEqual(harnessBefore);
  },
);
