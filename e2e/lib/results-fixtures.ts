// J03.L4 (HR-JRN-07/12): Results run / baseline / mixed-evaluator-version fixtures and a
// read-only reader of org A's Results state. Everything goes through public
// /model-hub/ endpoints; no table is written and no model/provider request is made.
//
// Backend facts (futureagi/, outside ee/), quoted file:line:
//  * Dataset version seed: POST datasets/<id>/versions/ with explicit items -> 201
//    (model_hub/views/dataset_versions.py:142,174; model_hub/urls.py datasets/<id>/versions/).
//  * External metric: POST datasets/<id>/external-metrics/ -> metric_id + evaluator_version_id
//    (model_hub/views/external_metrics.py:59-101). The metric key hashes name AND source_hash
//    (model_hub/services/external_metrics.py:90-93), so the same name with a different
//    source_hash is a distinct metric with its own evaluator version
//    (model_hub/views/external_metrics.py:56 operation_description).
//  * External run: POST /model-hub/experiment-runs/ {run_id, dataset_version_id, expected_items,
//    evaluator_metric_ids} -> 200 (model_hub/views/experiment_run_api.py:110-160;
//    model_hub/serializers/experiment_run_api.py:65-79). A run records evaluator versions by
//    pinning the metrics' versions at creation (header field evaluator_bindings,
//    experiment_run_api.py:81).
//  * Finishing a run: POST experiment-runs/<id>/results/ with every planned identity terminal
//    derives status completed (views/experiment_run_api.py:223,226-291;
//    serializers/experiment_run_api.py:228-296; receipt_key, status in completed|failed|skipped).
//  * Baseline pin: PUT datasets/<id>/baseline/ {run_id}; the run must be completed or partial
//    and not non_final else 409, absent run 404 (model_hub/views/dataset_runs.py:139-158;
//    model_hub/services/dataset_runs.py:48,257-285). GET baseline/ reads it (dataset_runs.py:120-126);
//    foreign/other-org dataset -> 404 (dataset_runs.py:38-41,121-123). Writes need workspace
//    write access (dataset_runs.py:44-53): 403 before the dataset lookup for a read-only member.
//  * Results routes: runs/ = ResultsRunsView (model_hub/views/results_runs.py:21-29) ->
//    list_results_runs, dataset not visible -> 404 (model_hub/services/results_catalog.py:43-46,860);
//    results/ = DatasetResultsView (model_hub/views/dataset_results.py:26-33) -> select_results
//    (model_hub/services/results_selection.py:785-788); results/analysis/ = ResultsAnalysisView
//    (model_hub/views/results_analysis.py:95-132).
//  * baseline param: "none" or a run id (model_hub/serializers/results_runs.py:26-29). With no
//    baseline param the dataset's pin applies (results_catalog.py:308-316 pinned_baseline;
//    results_analysis.py:124-129 for analysis); "none" ignores the pin; the baseline run is
//    authorized with the selection (results_selection.py:793-797) and for analysis must be in
//    the selected runs else 400 (results_analysis.py:119-122).
//  * Unknown run on the path's dataset -> 404 (results_catalog.py:112-121 checked_runs;
//    results_analysis.py:116-118). Runs from another org are never found on a B dataset.
//  * Mixed evaluator versions: runs must share version, plan and evaluator binding signature else
//    ResultsReadError 409 (results_selection.py:809-820; ResultsReadError default status 409,
//    results_catalog.py:35-40). Analysis shares _select_population (results_selection.py:871-899),
//    DRF carries the 409. runs/ exposes comparison_group, the digest of version+plan+bindings
//    (results_catalog.py:671-677), which the seeder uses to confirm the sets really differ.
//  * A borrowed X-Organization-Id of another org is refused during authentication with a 403
//    PermissionDenied (accounts/authentication.py:606-634).
//
// PRODUCT GAP (not built here): no deployed runtime reader of API_CONTRACT_EXCEPTIONS exists;
// frontend/src/api/contracts/api-contract-exceptions.js is source-only.
import { createHash, randomUUID } from 'node:crypto';

export type ResultsSend = <T>(method: string, path: string, data?: unknown,
  params?: Record<string, string | number>) => Promise<{ status: number; body: T }>;

export class ResultsSeedError extends Error {
  constructor(message: string) { super(`results seed: ${message}`); this.name = 'ResultsSeedError'; }
}

export const fingerprint = (value: unknown) =>
  `sha256:${createHash('sha256').update(JSON.stringify(value)).digest('hex')}`;
const sha256Hex = (text: string) => createHash('sha256').update(text).digest('hex');

export interface RunSet { runIds: string[] }
export interface ResultsFixtures {
  datasetId: string;
  versionId: string;
  exampleId: string;
  inputText: string;
  baselineNone: RunSet;
  pinned: RunSet & { baselineRunId: string };
  mixed: RunSet & { metricIds: [string, string]; evaluatorVersionIds: [string, string] };
  allRunIds: string[];
}
export interface SeedOptions { datasetId: string; suffix: string; randomUuid?: () => string }

type Wrapped<T> = { result: T };

/** Status-only failure: a response body is never echoed. */
function need(label: string, got: number, want: number) {
  if (got !== want) throw new ResultsSeedError(`${label}: expected ${want}, got ${got}`);
}

export async function seedResultsFixtures(send: ResultsSend, opts: SeedOptions): Promise<ResultsFixtures> {
  const uuid = opts.randomUuid ?? randomUUID;
  const ds = opts.datasetId;
  const exampleId = uuid();
  const inputText = `e2e-results-${opts.suffix}`;
  const version = await send<Wrapped<{ id: string }>>('POST', `/model-hub/datasets/${ds}/versions/`,
    { items: [{ input: { text: inputText }, example_id: exampleId }] });
  need('dataset version seed', version.status, 201);
  const versionId = version.body.result.id;

  // Same name, different source_hash -> two distinct metrics and evaluator versions.
  const metric = async (n: number) => {
    const r = await send<Wrapped<{ metric_id: string; evaluator_version_id: string }>>('POST',
      `/model-hub/datasets/${ds}/external-metrics/`,
      { name: `e2e-results-metric-${opts.suffix}`, output_type: 'pass_fail', higher_is_better: true,
        source_hash: sha256Hex(`e2e-results-evaluator-${opts.suffix}-v${n}`) });
    need(`external metric ${n}`, r.status, 200);
    return r.body.result;
  };
  const m1 = await metric(1);
  const m2 = await metric(2);

  const plan = [{ example_id: exampleId, trial_number: 1 }];
  const run = async (label: string, evaluators: string[], finish: boolean) => {
    const id = uuid();
    const r = await send('POST', '/model-hub/experiment-runs/',
      { run_id: id, dataset_version_id: versionId, expected_items: plan, evaluator_metric_ids: evaluators });
    need(`${label} run create`, r.status, 200);
    if (finish) {
      const done = await send<Wrapped<{ run: { status: string } }>>('POST', `/model-hub/experiment-runs/${id}/results/`,
        { items: [{ example_id: exampleId, trial_number: 1, receipt_key: `e2e-${opts.suffix}-${id}`,
          status: 'completed', output: { text: 'ok' } }] });
      need(`${label} run results`, done.status, 200);
      if (done.body.result.run.status !== 'completed') throw new ResultsSeedError(`${label} run did not finalize`);
    }
    return id;
  };
  const none = await run('baseline=none', [], true);
  const pinnedBase = await run('pinned baseline', [], true);
  const pinnedCand = await run('pinned candidate', [], true);
  const mix1 = await run('mixed evaluator 1', [m1.metric_id], false);
  const mix2 = await run('mixed evaluator 2', [m2.metric_id], false);

  const pin = await send('PUT', `/model-hub/datasets/${ds}/baseline/`, { run_id: pinnedBase });
  need('baseline pin', pin.status, 200);

  // The catalog's comparison_group digests version+plan+bindings: confirm what we built.
  const listed = await send<Wrapped<{ results: { run_id: string; comparison_group: string | null }[] }>>(
    'GET', `/model-hub/datasets/${ds}/runs/`);
  need('runs list', listed.status, 200);
  const group = (id: string) => listed.body.result.results.find(r => r.run_id === id)?.comparison_group;
  if (!group(pinnedBase) || group(pinnedBase) !== group(pinnedCand) || group(pinnedBase) !== group(none))
    throw new ResultsSeedError('baseline sets are not one comparison group');
  if (!group(mix1) || !group(mix2) || group(mix1) === group(mix2) || group(mix1) === group(pinnedBase))
    throw new ResultsSeedError('mixed set does not differ in evaluator bindings');

  return {
    datasetId: ds, versionId, exampleId, inputText,
    baselineNone: { runIds: [none] },
    pinned: { runIds: [pinnedBase, pinnedCand], baselineRunId: pinnedBase },
    mixed: { runIds: [mix1, mix2], metricIds: [m1.metric_id, m2.metric_id],
      evaluatorVersionIds: [m1.evaluator_version_id, m2.evaluator_version_id] },
    allRunIds: [none, pinnedBase, pinnedCand, mix1, mix2],
  };
}

export interface ResultsAnswerAttempt {
  method: 'GET'; path: string; source: string;
  answer: { name: string; orgA: number; orgB: number; ownerOnly?: boolean };
}
export interface ResultsRefusalAttempt {
  method: 'GET'; path: string; source: string;
  refusal: { name: string; status: number; borrowOrgA?: boolean; absent: Record<string, string> };
}

/** Attempts sent against A's dataset by every actor: answer by organization (spec `answer` shape). */
export function resultsAttempts(f: ResultsFixtures): ResultsAnswerAttempt[] {
  const base = `/model-hub/datasets/${f.datasetId}/`;
  const [n] = f.baselineNone.runIds;
  const [p, c] = f.pinned.runIds;
  const [m1, m2] = f.mixed.runIds;
  const ok = (name: string, path: string, source: string): ResultsAnswerAttempt =>
    ({ method: 'GET', path: `${base}${path}`, source,
      answer: { name, orgA: 200, orgB: 404, ownerOnly: path.startsWith('results') } });
  const mixed = (name: string, path: string): ResultsAnswerAttempt => ({ method: 'GET', path: `${base}${path}`,
    source: 'results_selection.py:812-820 (409 mixed bindings); results_catalog.py:43-46 (404 foreign)',
    answer: { name, orgA: 409, orgB: 404, ownerOnly: true } });
  return [
    ok('results/ baseline=none', `results/?runs=${n}&baseline=none`, 'results_selection.py:785-788; serializers/results_runs.py:26-29'),
    ok('results/analysis/ baseline=none', `results/analysis/?runs=${n}&baseline=none`, 'results_analysis.py:95-132'),
    ok('results/ pinned baseline', `results/?runs=${p},${c}&baseline=${p}`, 'results_catalog.py:308-316; results_selection.py:793-797'),
    ok('results/ implicit pinned baseline', `results/?runs=${p},${c}`, 'results_catalog.py:308-316 (pin applies when param absent)'),
    ok('results/analysis/ pinned baseline', `results/analysis/?runs=${p},${c}&baseline=${p}`, 'results_analysis.py:119-129'),
    ok('results/analysis/ implicit pinned baseline', `results/analysis/?runs=${p},${c}`, 'results_analysis.py:124-129'),
    mixed('results/ mixed evaluator versions', `results/?runs=${m1},${m2}&baseline=none`),
    mixed('results/analysis/ mixed evaluator versions', `results/analysis/?runs=${m1},${m2}&baseline=none`),
    ok('runs/ pinned baseline', `runs/?baseline=${p}`, 'results_runs.py:21-29; results_catalog.py:860'),
    ok('baseline/ read', 'baseline/', 'views/dataset_runs.py:120-126'),
  ];
}

/** B's own dataset must not resolve any A run (404), nor echo A values. */
export function foreignOwnDatasetRefusals(f: ResultsFixtures, ownDatasetId: string, inputText = f.inputText,
): ResultsRefusalAttempt[] {
  const own = `/model-hub/datasets/${ownDatasetId}/`;
  const out: ResultsRefusalAttempt[] = [];
  const sets: [string, string[]][] = [['baseline=none run', f.baselineNone.runIds], ['pinned set', f.pinned.runIds],
    ['mixed set', f.mixed.runIds]];
  for (const [label, ids] of sets) {
    const absent = { 'A run id': ids[0], 'A example id': f.exampleId, 'A dataset version id': f.versionId,
      'A seeded input': inputText };
    const runs = ids.join(',');
    out.push({ method: 'GET', path: `${own}results/?runs=${runs}&baseline=none`,
      source: 'results_catalog.py:112-121 checked_runs 404',
      refusal: { name: `own dataset results/ with A ${label}`, status: 404, absent } },
    { method: 'GET', path: `${own}results/analysis/?runs=${runs}&baseline=none`,
      source: 'results_analysis.py:108-118 404',
      refusal: { name: `own dataset results/analysis/ with A ${label}`, status: 404, absent } });
  }
  return out;
}

/** A borrowed A organization header on A's dataset: refused in authentication (403). */
export function borrowedHeaderRefusals(f: ResultsFixtures): ResultsRefusalAttempt[] {
  const base = `/model-hub/datasets/${f.datasetId}/`;
  const absent = { 'A run id': f.baselineNone.runIds[0], 'A example id': f.exampleId,
    'A dataset version id': f.versionId, 'A seeded input': f.inputText };
  return ['results/', 'results/analysis/'].map(route => ({ method: 'GET' as const,
    path: `${base}${route}?runs=${f.baselineNone.runIds[0]}&baseline=none`,
    source: 'accounts/authentication.py:606-634 (403 organization_unavailable)',
    refusal: { name: `${route} under borrowed org A headers`, status: 403, borrowOrgA: true, absent } }));
}

/** Value-free structure: key names only, arrays folded to the union of their element shapes. */
function shapeOf(value: unknown, depth = 0): unknown {
  if (Array.isArray(value)) {
    const merged: Record<string, unknown> = {};
    for (const item of value) Object.assign(merged, { v: shapeOf(item, depth + 1) });
    return value.length ? [merged.v] : [];
  }
  if (value && typeof value === 'object') {
    if (depth > 6) return 'object';
    return Object.fromEntries(Object.entries(value as Record<string, unknown>).sort(([a], [b]) => a < b ? -1 : 1)
      .map(([k, v]) => [k, shapeOf(v, depth + 1)]));
  }
  return value === null ? 'null' : typeof value;
}

const RUN_FIELDS = ['run_id', 'status', 'dataset_version_id', 'comparison_group', 'counts', 'label', 'ordinal'];

export interface ResultsState {
  runs: string; baseline: string; resultsShape: string; analysisShape: string;
  statuses: { runs: number; baseline: number; results: number; analysis: number };
  combined: string;
}

/** Pure read-only: four GETs, sha256 fingerprints only; a non-200 is recorded, never thrown. */
export async function readResultsState(send: ResultsSend, f: ResultsFixtures): Promise<ResultsState> {
  const base = `/model-hub/datasets/${f.datasetId}/`;
  const [p, c] = f.pinned.runIds;
  const runs = await send<Wrapped<{ results?: Record<string, unknown>[]; count?: number; pinned_run_id?: string | null }>>(
    'GET', `${base}runs/`);
  const baseline = await send<Wrapped<Record<string, unknown>>>('GET', `${base}baseline/`);
  const results = await send<Wrapped<unknown>>('GET', `${base}results/?runs=${p},${c}&baseline=none`);
  const analysis = await send<Wrapped<unknown>>('GET', `${base}results/analysis/?runs=${p},${c}&baseline=${p}`);
  const rows = (runs.body?.result?.results ?? []).map(r =>
    Object.fromEntries(RUN_FIELDS.filter(k => k in r).map(k => [k, r[k]])))
    .sort((a, b) => String(a.run_id) < String(b.run_id) ? -1 : 1);
  const state = {
    runs: fingerprint({ count: runs.body?.result?.count, pinned: runs.body?.result?.pinned_run_id, rows }),
    baseline: fingerprint(baseline.body?.result ?? null),
    resultsShape: fingerprint(shapeOf(results.body?.result)),
    analysisShape: fingerprint(shapeOf(analysis.body?.result)),
    statuses: { runs: runs.status, baseline: baseline.status, results: results.status, analysis: analysis.status },
  };
  return { ...state, combined: fingerprint(state) };
}
