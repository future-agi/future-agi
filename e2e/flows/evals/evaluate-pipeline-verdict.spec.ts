import { test, expect } from '../../lib/fixtures';
import { ApiClient } from '../../lib/api-client';
import { POLL } from '../../lib/state-probe';
import { E2E } from '../../lib/env';
import { flowAnnotation } from '../../lib/flow-meta';

// sdk/urls.py: CICDEvaluationsView and CICDEvaluationVerdictView, both behind
// APIKeyAuthentication (the X-Api-Key / X-Secret-Key pair).
const PIPELINE = '/sdk/api/v1/evaluate-pipeline/';
const VERDICT = '/sdk/api/v1/evaluate-pipeline/verdict/';
// CICDJobSerializer only accepts observe projects.
const PROJECTS = '/tracer/project/';
// model_hub/system_evals/function/equals.yaml: a shipped code (function) eval
// with a Pass/Fail output and no model, so every verdict is deterministic.
const TEMPLATE = 'equals';
const ROWS = 4;

interface Accepted { status: boolean; result: { message: string; project_name: string; version: string; evaluation_run_id: string } }
interface Gate { eval_template: string; min?: number; max_drop?: number }
interface GateResult { eval_template: string; candidate: number | null; baseline: number | null; delta: number | null;
  min: number | null; max_drop: number | null; passed: boolean | null; reason: string }
interface Verdict { status: boolean; result: { status: 'processing' | 'completed'; message: string; verdict?: 'pass' | 'fail' | 'inconclusive';
  candidate?: { version: string; id: string }; baseline?: { version: string; id: string } | null; gates?: GateResult[] } }
interface RunRow { id: string; version: string; total: number; completed: number; passed: number }

test('EVAL-E2E-023: pipeline verdict passes a candidate that meets its gate and fails a regression', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-023', area: 'evals',
    userGoal: 'A CI job records a baseline and two candidate versions through the evaluate-pipeline API with API credentials, then asks for a gate verdict on each candidate and gets pass for the one that holds up and fail for the one that regresses',
    steps: ['create an observe project and confirm the shipped equals template is a model-free Pass/Fail code eval',
      'submit a baseline run whose four rows all match, a candidate run with three of four matching, and a regressing candidate with one of four matching, using the org API key pair',
      'poll the verdict route for the passing candidate against the baseline with a min 50 and max_drop 30 gate until it reports completed',
      'poll the verdict route for the regressing candidate with a min-only gate and with a max_drop-only gate',
      'ask for a verdict on a version that was never submitted'],
    backendChecks: [
      'each submitted version has exactly one run in PG tracer_evaluation_run for the project, with four completed evaluations whose passed counts are 4, 3 and 1',
      'the passing candidate gets verdict pass, gate reason met, scores 75 vs 100 and delta -25, and names both runs by version and id',
      'the regressing candidate fails with below_min under the min gate and with drop_exceeds_max under the max_drop gate, scored 25 vs 100',
      'an unknown candidate version returns 404 with code not_found',
      'polling the verdict route creates no runs and no evaluations',
    ],
  }),
}, async ({ actor, probe, request }, testInfo) => {
  // Setup and three submissions take seconds; four sequential verdict polls
  // each get the Temporal eval budget (EVAL_RESULT, 90 s), plus headroom.
  test.setTimeout(480_000);
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const projectName = `e2e-pipeline-verdict-${suffix}`;
  const versions = { baseline: `baseline-${suffix}`, good: `candidate-good-${suffix}`, bad: `candidate-bad-${suffix}` };
  const sdk = new ApiClient(request, E2E.apiUrl, { 'X-Api-Key': actor.apiKey, 'X-Secret-Key': actor.secretKey });

  const templates = await probe.pg<{ owner: string; eval_type: string; output: string; required_keys: string[]; has_models: boolean }>(
    `SELECT owner, eval_type, config->>'output' AS output, config->'required_keys' AS required_keys,
       config ? 'models' AS has_models
     FROM model_hub_evaltemplate WHERE name = $1 AND organization_id IS NULL AND deleted = false`, [TEMPLATE]);
  expect(templates).toEqual([{ owner: 'system', eval_type: 'code', output: 'Pass/Fail',
    required_keys: ['text', 'expected_text'], has_models: false }]);

  const project = await actor.api.post<{ result: { project_id: string } }>(PROJECTS, {
    name: projectName, trace_type: 'observe', model_type: 'GenerativeLLM' });
  const projectId = project.result.project_id;

  // Row i matches when text equals expected_text exactly (case-sensitive by default).
  const rows = (matching: number) => {
    const expected = Array.from({ length: ROWS }, (_, i) => `answer-${i}-${suffix}`);
    return { text: expected.map((value, i) => (i < matching ? value : `${value}-changed`)), expected_text: expected };
  };
  const submit = async (version: string, matching: number) => {
    const body = await sdk.post<Accepted>(PIPELINE, { project_name: projectName, version,
      eval_data: [{ eval_template: TEMPLATE, inputs: rows(matching) }] });
    expect(body.status).toBe(true);
    expect(body.result).toMatchObject({ project_name: projectName, version });
    return body.result.evaluation_run_id;
  };
  const runIds = {
    baseline: await submit(versions.baseline, ROWS),
    good: await submit(versions.good, 3),
    bad: await submit(versions.bad, 1),
  };
  await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
    projectName, projectId, versions, runIds, organizationId: actor.organizationId, workspaceId: actor.workspaceId }) });

  const storedRuns = () => probe.pg<RunRow>(
    `SELECT r.id, r.version,
       count(e.id)::int AS total,
       count(e.id) FILTER (WHERE e.status = 'completed')::int AS completed,
       count(e.id) FILTER (WHERE e.status = 'completed' AND e.output_bool)::int AS passed
     FROM tracer_evaluation_run r
     LEFT JOIN tracer_evaluation_result x ON x.evaluation_run_id = r.id AND x.deleted = false
     LEFT JOIN model_hub_evaluation e ON e.id = x.evaluation_id
     WHERE r.project_id = $1 AND r.deleted = false
     GROUP BY r.id, r.version`, [projectId]);
  const storedRunsByVersion = async () =>
    Object.fromEntries((await storedRuns()).map(({ version, ...row }) => [version, row]));

  // When a verdict never completes, record every seeded evaluation as stored: whether it never left
  // pending, is still processing, or ended with an error tells the stalls apart.
  const storedEvaluations = () => probe.pg(
    `SELECT r.version, e.id, e.status, e.error_message, e.eval_template_id, e.created_at, e.updated_at
     FROM tracer_evaluation_run r
     JOIN tracer_evaluation_result x ON x.evaluation_run_id = r.id AND x.deleted = false
     JOIN model_hub_evaluation e ON e.id = x.evaluation_id
     WHERE r.project_id = $1 AND r.deleted = false
     ORDER BY r.version, e.created_at`, [projectId]);

  const verdict = async (candidate: string, gates: Gate[], baseline?: string) => {
    let last: Verdict | undefined;
    try {
      await expect.poll(async () => {
        last = await sdk.post<Verdict>(VERDICT, { project_name: projectName, candidate_version: candidate,
          ...(baseline ? { baseline_version: baseline } : {}), gates });
        expect(last.status).toBe(true);
        return last.result.status;
      }, { ...POLL.EVAL_RESULT, message: `verdict for ${candidate} never completed` }).toBe('completed');
    } catch (error) {
      await testInfo.attach(`stalled-evaluations-${candidate}`, { contentType: 'application/json',
        body: JSON.stringify({ lastVerdict: last, evaluations: await storedEvaluations() }, null, 2) });
      throw error;
    }
    await testInfo.attach(`verdict-${candidate}-${gates.map(g => Object.keys(g).join('+')).join(',')}`,
      { contentType: 'application/json', body: JSON.stringify(last) });
    return last!.result;
  };

  await test.step('passing candidate: min and max_drop against the baseline are met', async () => {
    const gate = { eval_template: TEMPLATE, min: 50, max_drop: 30 };
    const result = await verdict(versions.good, [gate], versions.baseline);
    expect(result.verdict).toBe('pass');
    expect(result.candidate).toEqual({ version: versions.good, id: runIds.good });
    expect(result.baseline).toEqual({ version: versions.baseline, id: runIds.baseline });
    expect(result.gates).toEqual([{ eval_template: TEMPLATE, candidate: 75, baseline: 100, delta: -25,
      min: 50, max_drop: 30, passed: true, reason: 'met' }]);
  });

  await test.step('storage: three runs, every evaluation completed, passed counts 4/3/1', async () => {
    const byVersion = await storedRunsByVersion();
    await testInfo.attach('stored-runs', { contentType: 'application/json', body: JSON.stringify(byVersion) });
    // The verdict reported the candidate and baseline complete. The regressing
    // run may still be draining, so only its presence is asserted here.
    expect(byVersion[versions.baseline]).toEqual({ id: runIds.baseline, total: ROWS, completed: ROWS, passed: ROWS });
    expect(byVersion[versions.good]).toEqual({ id: runIds.good, total: ROWS, completed: ROWS, passed: 3 });
    expect(Object.keys(byVersion).sort()).toEqual(Object.values(versions).sort());
  });

  await test.step('regressing candidate: below_min under a min gate', async () => {
    const result = await verdict(versions.bad, [{ eval_template: TEMPLATE, min: 50 }]);
    expect(result.verdict).toBe('fail');
    expect(result.baseline).toBeNull();
    expect(result.gates).toEqual([{ eval_template: TEMPLATE, candidate: 25, baseline: null, delta: null,
      min: 50, max_drop: null, passed: false, reason: 'below_min' }]);
  });

  await test.step('regressing candidate: drop_exceeds_max under a max_drop gate', async () => {
    const result = await verdict(versions.bad, [{ eval_template: TEMPLATE, max_drop: 30 }], versions.baseline);
    expect(result.verdict).toBe('fail');
    expect(result.candidate).toEqual({ version: versions.bad, id: runIds.bad });
    expect(result.gates).toEqual([{ eval_template: TEMPLATE, candidate: 25, baseline: 100, delta: -75,
      min: null, max_drop: 30, passed: false, reason: 'drop_exceeds_max' }]);
  });

  await test.step('unknown candidate version is not found', async () => {
    const missing = await sdk.request<{ code: string }>('post', VERDICT, { data: { project_name: projectName,
      candidate_version: `never-submitted-${suffix}`, gates: [{ eval_template: TEMPLATE, min: 50 }] } });
    expect(missing.status, JSON.stringify(missing.body)).toBe(404);
    expect(missing.body.code).toBe('not_found');
  });

  await test.step('storage: polling the verdict wrote nothing', async () => {
    const after = await storedRunsByVersion();
    await testInfo.attach('stored-runs-after', { contentType: 'application/json', body: JSON.stringify(after) });
    expect(after).toEqual({
      [versions.baseline]: { id: runIds.baseline, total: ROWS, completed: ROWS, passed: ROWS },
      [versions.good]: { id: runIds.good, total: ROWS, completed: ROWS, passed: 3 },
      [versions.bad]: { id: runIds.bad, total: ROWS, completed: ROWS, passed: 1 },
    });
  });
});
