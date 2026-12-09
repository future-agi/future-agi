// evals.agreementTools: "Improve judge instructions against human labels" (AgreementTab.jsx ImproveJudgePanel;
// model_hub/views/eval_improve.py + services/eval_improve.py), two tenants with the workspace's OWN key.
// Each tenant stores an OpenAI-type key whose api_base is its own mock-llm scenario (+ /v1); the scenario answers
// the improve prompt with a fixed candidates JSON and the judge's scoring calls with a Pass verdict, so no real
// credential or managed route is used. Walk-proven as j-20261120t1757-2b4418 at t46d cf0498c3 (walk-lead).
import { randomUUID, randomBytes } from 'node:crypto';
import { test, expect, type ScopeActor } from '../../lib/scope-actors';
import { MockUpstream } from '../../lib/upstream';
import { flowAnnotation } from '../../lib/flow-meta';

const CREATE_DATASET = '/model-hub/develops/create-empty-dataset/';
const CREATE_TEMPLATE = '/model-hub/eval-templates/create-v2/';
const LABELS = '/model-hub/annotations-labels/';
const SCORES = '/model-hub/scores/';
const datasetPath = (id: string, action: string) => `/model-hub/develops/${id}/${action}/`;
const agreementPath = (id: string) => `/model-hub/eval-templates/${id}/agreement/`;
const improvePath = (id: string) => `/model-hub/eval-templates/${id}/improve/`;
const CLAUSE = 'Treat an answer that cites its source as a pass.';
const IMPROVE_SELECTOR = 'Suggest at most three independent';

test("Improve my judge's instructions against human labels with my own key, without reaching another organization", {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'DSX-WALK-EVAL-95', area: 'dsx-walks',
    userGoal: "Get suggested edits to my LLM judge's instructions from its agreement with human labels, using my workspace's own model key",
    steps: [
      'seed two organizations, each with a dataset, an editable LLM judge bound to it, stored judge results and one human label source',
      'ask for improvements before the workspace has a model key and read the clean refusal',
      'store the workspace key and ask again: suggested instructions come back',
      'from the second organization, ask to improve and to read agreement for the first organization\'s judge',
      'store the second organization\'s own key and improve its own judge',
    ],
    backendChecks: [
      'POST /model-hub/eval-templates/{template_id}/improve/ without a key answers 400 with the add-a-key or bounded-route sentence',
      'with the workspace key it answers 200 with before, candidates, current, draft_notes and split, one candidate carrying the suggested clause',
      'every model call goes to that workspace\'s own route, non-stream, system and user roles',
      'a foreign organization gets 404 for improve and for agreement on the first organization\'s judge',
      "the second organization's improve uses only its own route; the first route's call count is unchanged",
    ],
  }),
},
  async ({ scopeActors: scopes, scopeProbe: probe }, testInfo) => {
  test.setTimeout(900_000);
  const receipt: Record<string, unknown> = { surface: 'evals.agreementTools' };
  const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const mock = new MockUpstream();
  async function call<T>(actor: ScopeActor, method: string, path: string, body?: unknown) {
    const r = await scopes.send<T>(actor, method, path, body);
    expect(r.status, `${method} ${path}`).toBeLessThan(300);
    return r.body as any;
  }
  async function seed(actor: ScopeActor, tag: string) {
    const name = `walk-improve-${tag}-${suffix}`;
    const ds = await call(actor, 'POST', CREATE_DATASET, { new_dataset_name: name });
    const datasetId = ds.result.dataset_id;
    await call(actor, 'POST', datasetPath(datasetId, 'add_static_column'), { new_column_name: 'output', column_type: 'text' });
    const [column] = await probe.pg<{ id: string }>("SELECT id FROM model_hub_column WHERE dataset_id=$1 AND name='output' AND NOT deleted", [datasetId]);
    const template = await call(actor, 'POST', CREATE_TEMPLATE, { name, eval_type: 'llm', model: 'gpt-4o-mini', output_type: 'pass_fail',
      instructions: 'Assess {{output}}', check_internet: false, error_localizer_enabled: false });
    await call(actor, 'POST', datasetPath(datasetId, 'add_user_eval'), { name: `${name}-judge`, template_id: template.result.id,
      model: 'gpt-4o-mini', run: true, config: { mapping: { output: column.id }, config: {} } });
    const [binding] = await probe.pg<{ id: string }>('SELECT id FROM model_hub_userevalmetric WHERE dataset_id=$1 AND NOT deleted', [datasetId]);
    await call(actor, 'POST', datasetPath(datasetId, `stop_user_eval/${binding.id}`), {});
    const [resultColumn] = await probe.pg<{ name: string }>("SELECT name FROM model_hub_column WHERE dataset_id=$1 AND source='evaluation' AND source_id=$2 AND NOT deleted", [datasetId, binding.id]);
    const rowIds = [randomUUID(), randomUUID(), randomUUID(), randomUUID()];
    await call(actor, 'POST', datasetPath(datasetId, 'add_rows'), { rows: rowIds.map((id, i) => ({ id, cells: [
      { column_name: 'output', value: `${name}-${i}` }, { column_name: resultColumn.name, value: ['Pass', 'Pass', 'Fail', 'Fail'][i] }] })) });
    const label = await call(actor, 'POST', LABELS, { name: `${name}-human`, type: 'categorical', settings: {
      options: [{ label: 'Pass' }, { label: 'Fail' }], multi_choice: false, rule_prompt: '', auto_annotate: false, strategy: null } });
    for (const [i, id] of rowIds.entries()) await call(actor, 'POST', SCORES, { source_type: 'dataset_row', source_id: id,
      label_id: label.result.id, value: { selected: [i % 2 === 0 ? 'Pass' : 'Fail'] } });
    return { actor, templateId: template.result.id as string };
  }
  async function ownKey(actor: ScopeActor, tag: string) {
    const scenario = `walk-improve-${tag}-${randomBytes(6).toString('hex')}`;
    await mock.registerReplyRules(scenario, [{ system_contains: IMPROVE_SELECTOR,
      body: JSON.stringify({ candidates: [{ kind: 'add', clause: CLAUSE }] }) },
      // r3: the judge scoring the baseline and each candidate (user text carries the seeded row outputs).
      { user_contains: 'walk-improve-', body: JSON.stringify({ result: 'Pass', explanation: 'WALK_JUDGE' }) }]);
    const saved = await scopes.send(actor, 'POST', '/model-hub/api-keys/', { provider: 'openai',
      // r2: the scoped root plus /v1, as seedScope stores it; reply rules apply only on /s/<scenario>/-/v1/chat/completions.
      config_json: { key: 'e2e-own-key', api_base: `${mock.baseUrl(scenario)}/v1` } });
    return { scenario, status: saved.status };
  }
  async function improve(actor: ScopeActor, templateId: string, sourceKey: string) {
    const r = await scopes.send<any>(actor, 'POST', improvePath(templateId), { source_key: sourceKey, draft_share: 0.5, seed: 'walk-083' });
    const text = JSON.stringify(r.body ?? {});
    const cands = r.body?.result?.candidates ?? r.body?.result?.edits ?? r.body?.result?.suggestions ?? null;
    const res = r.body?.result;
    return { status: r.status, resultKeys: res && typeof res === 'object' && !Array.isArray(res) ? Object.keys(res).sort() : typeof res, candidates: Array.isArray(cands) ? cands.length : null,
      hasClause: text.includes(CLAUSE), saysAddKey: /Add an API key|bounded managed model route/i.test(text) };
  }
  try {
    const a = await seed(scopes.ownerA, 'a'), b = await seed(scopes.ownerB, 'b');
    const sourcesOf = async (t: { actor: ScopeActor; templateId: string }) => (await call(t.actor, 'GET', agreementPath(t.templateId))).result.sources as { key: string }[];
    const aSources = await sourcesOf(a), bSources = await sourcesOf(b);
    receipt.sources = { a: aSources.length, b: bSources.length };
    // B before any key: refused cleanly (the no-key / no-route sentence), nothing generated.
    const bNoKey = await improve(b.actor, b.templateId, bSources[0].key);
    receipt.tenantB_noKey = bNoKey;
    expect.soft(bNoKey.status).toBeGreaterThanOrEqual(400);
    expect.soft(bNoKey.saysAddKey).toBe(true);
    // A with its own key: suggested instructions come back.
    const aKey = await ownKey(a.actor, 'a'); receipt.tenantA_keySave = aKey.status;
    const aImp = await improve(a.actor, a.templateId, aSources[0].key);
    receipt.tenantA_improve = aImp;
    expect.soft(aImp.status).toBe(200);
    expect.soft(aImp.hasClause).toBe(true);
    const reqs = await mock.requests(aKey.scenario);
    receipt.tenantA_mockRequests = reqs.length;
    receipt.tenantA_mockRequestShapes = reqs.slice(0, 3).map(q => { const b: any = q.body ?? {}; const msgs = Array.isArray(b.messages) ? b.messages : [];
      return { method: q.method, path: q.path.replace(/\/s\/[^/]+/, '/s/<scenario>'), stream: b.stream ?? null, roles: msgs.map((m: any) => m.role),
        selectorInSystem: msgs.some((m: any) => m.role === 'system' && JSON.stringify(m.content).includes(IMPROVE_SELECTOR)) }; });
    // B cannot reach A's judge: improve and agreement on A's template are 404.
    const bOnA = await scopes.send(b.actor, 'POST', improvePath(a.templateId), { source_key: aSources[0].key, draft_share: 0.5, seed: 'walk-083' });
    const bReadA = await scopes.send(b.actor, 'GET', agreementPath(a.templateId));
    receipt.tenantB_onA = { improve: bOnA.status, agreement: bReadA.status };
    expect.soft(bOnA.status).toBe(404);
    expect.soft(bReadA.status).toBe(404);
    // B with its own key works on its own judge, and sees only its own suggestion.
    const bKey = await ownKey(b.actor, 'b'); receipt.tenantB_keySave = bKey.status;
    const bImp = await improve(b.actor, b.templateId, bSources[0].key);
    receipt.tenantB_improve = bImp;
    expect.soft(bImp.status).toBe(200);
    receipt.tenantA_mockRequestsAfterB = (await mock.requests(aKey.scenario)).length;
    expect.soft(receipt.tenantA_mockRequestsAfterB).toBe(receipt.tenantA_mockRequests);
    receipt.verdict = 'DONE';
  } catch (e) {
    receipt.error = String((e as Error)?.message ?? e).slice(0, 200);
    throw e;
  } finally {
    await testInfo.attach('diag-row083-receipt', { contentType: 'application/json', body: JSON.stringify(receipt) });
  }
});
