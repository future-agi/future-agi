import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// API-level on purpose, as run-ask-evaluation.spec.ts (SIM-E2E-059) is: the run's Evaluate tab (SIM-E2E-058) has no
// picker of saved evaluations yet, and this flow drives the route that picker will call to fill itself. Scope, read
// it before extending: the question is what the listing says about evaluations this flow minted (minted names; the shared actor's organisation holds
// other evaluations, system ones included, and none of them is asserted) and whether the check takes what the
// listing offered. No ask is launched and no grading runs, so no model is involved. Which kind each key starts on
// is covered by the backend tests (simulate/tests/test_ask_listing.py) beyond the two keys used here.
//
// Deliberate failures, one run per check, each perturbing the input side only (never a value the assertion also
// reads); each must fail on that check and no earlier one:
// 1. apply the applied template with no mapping (the row exists, but the listing does not count it as applied): the
//    applied one is listed after the plain one, with a null eval_config_id. Run 47302014960 failed so at check 1.
// 2. write the applied template's instructions with another input key than the one expected: the listed keys are
//    not [inputKey, 'tool_calls'].
// 3. send 'audio' where the listing has no kind for an input: the check answers 400, not 200.
// 3b. in the second check, send 'transcript' in place of the scenario (the seeded call has none): ready is 0 and
//    the refusal is nothing_ready, not ready 1 with no refusal.
// 4. mint the refused evaluation as an agent eval with a Yes/No choice: it is listed, and the check takes it.

// Routes, pinned from simulate/urls.py: the listing (v3-test-execution-ask-evaluations), the check, and the route
// that applies an eval to a run's environment (run-tests-add-eval-configs), served under /simulate/.
const evaluationsRoute = (run: string) => `/simulate/v3/test-executions/${run}/asks/evaluations/`;
const checkRoute = (run: string) => `/simulate/v3/test-executions/${run}/asks/check/`;
const applyRoute = (runTest: string) => `/simulate/run-tests/${runTest}/eval-configs/`;
// frontend/src/utils/axios.js endpoints, as run-ask-evaluation.spec.ts reaches create-v2.
const TEMPLATES = '/model-hub/eval-templates/';

// The key an ask alone fills and the kind it starts on, pinned from simulate/services/call_evidence.py ASK_ONLY_KEYS
// (tool_calls -> Kind.TOOL_CALLS, value "tool_calls"), read the same on a text and a voice run.
const ASK_ONLY_KEY = 'tool_calls';
// The label of that kind, pinned from simulate/services/ask_engine.py KIND_LABELS (Kind.TOOL_CALLS).
const ASK_ONLY_LABEL = 'Tool calls';
// The kind the seeded call holds, sent for an input the listing has no kind for. The seeded call is a text call with
// a scenario and no transcript, messages or tool trace (lib/harness_environment_seed.py; run-ask-evaluation.spec.ts
// reads it as 'scenario'). The check's acceptance does not depend on what an input reads (simulate/services/
// run_asks.py list_run_evaluations), but its ready count does: a call is ready only when every kind it is asked for
// is there (simulate/services/ask_selection.py), and with none ready the check answers the nothing_ready refusal.
const FALLBACK_KIND = 'scenario';

interface Created { result: { id: string } }
interface Listed {
  name: string;
  description: string;
  eval_config_id: string | null;
  inputs: { key: string; label: string; kind: string | null }[];
}
interface Listing { evaluations: Listed[]; unavailable: { code: string; message: string } | null }
interface Check {
  requested: number;
  answers: number;
  credits_estimate: number | null;
  priced_by_use: string[];
  refusal: { code: string; message: string } | null;
  questions: { name: string; kinds: string[]; ready: number }[];
}
interface Refused { code: string; message: string }

test(
  'SIM-E2E-064: a person with a finished run sees which saved evaluations an ask can use, each with its inputs, and the check takes one that is listed',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-064',
      area: 'simulate',
      userGoal:
        'API-level: no screen offers this choice yet, so the flow reads the route that will fill it and does not claim what a screen shows. A person with a finished run opens the choice of saved evaluations for an ask and sees which ones they can use, the one applied to the run\'s environment first, each with the inputs it declares and the kind each input starts on, and then asks with one of them: the check takes the listed evaluation with the listed kinds, and an evaluation an ask cannot use is not offered.',
      steps: [
        'seed a finished run with one saved call (lib/simulate-seed.ts, seedHarnessEnvironment with a trial)',
        'create three evals through the endpoint the eval form uses: two agent evals with a Yes/No choice and two inputs each, and an llm eval',
        'apply one of the agent evals to the run\'s environment and read its config id',
        'read the run\'s list of evaluations an ask can use',
        'check the applied eval, by name and config id, on the one call with a mapping built from the listed inputs and their kinds',
        'check the llm eval by name',
      ],
      backendChecks: [
        'the listing answers 200 with no unavailable refusal; among the evals this flow created it holds the agent evals only, the one applied to the run first with the config id the run\'s eval config row holds, the other with a null eval_config_id, each with its own name and the description it was created with',
        'the applied eval\'s inputs are the two it declares: the minted key with kind null and label the key itself, and tool_calls with kind tool_calls and the label Tool calls; no input has the kind audio',
        'the check on the applied eval, by name and config id, with a mapping of the listed keys to the listed kinds (null sent as scenario) answers 200: requested 1, a question named by the eval with the sent kinds, priced by use holds the eval name; the seeded call holds no tool calls, so ready is 0 and the refusal is nothing_ready; the same check with every input reading the scenario the seeded call holds answers 200 with ready 1 and no refusal',
        'the llm eval is not in the listing, and the check refuses it with 409 eval_not_offered',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // seedHarnessEnvironment ~60 s, three template creates ~15 s, about 10 API calls and one Postgres read at up to
    // 3 s (45 s), headroom 60 s: 180 s. No CDC-fed read and no eval run: nothing here polls.
    test.setTimeout(180_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    // The applied name sorts after the plain one on purpose: the listing puts the applied first by being applied,
    // not by name.
    const applied = `e2e-ask64-zz-applied-${suffix}`;
    const plain = `e2e-ask64-aa-plain-${suffix}`;
    const refused = `e2e-ask64-llm-${suffix}`;
    const configName = `e2e-ask64-config-${suffix}`;
    const inputKey = `e2e_input_${suffix.replace(/-/g, '_')}`;

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, trial: true,
    });
    const runId = seed.testExecutionId!;
    const runTestId = seed.runTestId!;
    const callId = seed.callExecutionId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, runId, runTestId, callId, organizationId: actor.organizationId, inputKey,
      names: { applied, plain, refused, configName },
    }) });

    // The create-v2 body, pinned from model_hub/serializers/contracts.py EvalTemplateCreateV2RequestSerializer and the
    // view's agent branch (model_hub/views/separate_evals.py, eval_type "agent"), as run-ask-evaluation.spec.ts builds
    // it. required_keys are the {{...}} of the instructions: two inputs here, a key nothing fills and one only an ask
    // fills. Agent evals are what an ask can use (simulate/services/ask_engine.py configured_eval refuses the rest
    // with eval_not_offered), so the llm eval is the one the check refuses.
    const instructions = (name: string) =>
      `Reply with exactly this JSON: {"result": "Yes", "explanation": "${name} saw {{${inputKey}}} and {{${ASK_ONLY_KEY}}}"}`;
    // The listing serves the template's own description (services/run_asks.py _listing_entry).
    const described = (name: string) => `${name} description`;
    const agentBody = (name: string) => ({
      name, description: described(name), eval_type: 'agent', mode: 'quick', output_type: 'deterministic',
      pass_threshold: 0.5,
      choice_scores: { Yes: 1, No: 0 }, model: 'gpt-4o', instructions: instructions(name),
      check_internet: false, error_localizer_enabled: false,
    });
    const appliedId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, agentBody(applied))).result.id;
    const plainId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, agentBody(plain))).result.id;
    const refusedId = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
      name: refused, eval_type: 'llm', output_type: 'deterministic', pass_threshold: 0.5,
      choice_scores: { Yes: 1, No: 0 }, model: 'gpt-4o', instructions: instructions(refused),
      check_internet: false, error_localizer_enabled: false,
    })).result.id;

    // Apply one eval to the run's environment (the run test): the body is pinned from
    // simulate/serializers/requests/run_test_evals.py EvalConfigDefinitionSerializer (template_id, name, mapping).
    // The screen always sends a mapping (frontend/src/sections/common/EvalPicker/serializeEvalConfig.js); a row
    // with none is the harness's own result column and the listing does not count it as applied
    // (simulate/services/run_asks.py list_run_evaluations). The field it maps to is not read by the listing.
    await actor.api.post(applyRoute(runTestId), {
      evaluations_config: [{ template_id: appliedId, name: configName, mapping: { [inputKey]: 'transcript' } }],
    });
    const configs = await probe.pg<{ id: string }>(
      'SELECT id::text FROM simulate_eval_config WHERE run_test_id = $1 AND eval_template_id = $2 AND NOT deleted',
      [runTestId, appliedId]);
    expect(configs).toHaveLength(1);
    const configId = configs[0].id;
    await testInfo.attach('templates', { contentType: 'application/json', body: JSON.stringify({
      configId, templates: { appliedId, plainId, refusedId },
    }) });

    const send = <T>(method: 'get' | 'post', path: string, data?: unknown) =>
      actor.api.request<T>(method, path, { data });

    // Check 1: the listing (simulate/views/run_asks.py RunAskEvaluationsView; shape run_ask.py
    // AskEvaluationsResponseSerializer). The shared organisation holds other evals, so only the minted names are read,
    // in the order the listing gives them: the applied ones first, then by name (services/run_asks.py
    // list_run_evaluations).
    const listing = await send<Listing>('get', evaluationsRoute(runId));
    await testInfo.attach('listing', { contentType: 'application/json', body: JSON.stringify(listing) });
    expect(listing.status).toBe(200);
    expect(listing.body.unavailable).toBeNull();
    const minted = listing.body.evaluations.filter(one => [applied, plain].includes(one.name));
    // The two agent evals are read by their names (the llm eval is check 4's); the applied one comes first
    // although its name sorts last, and carries the config the run's row holds.
    expect(minted.map(one => one.name)).toEqual([applied, plain]);
    expect(minted.map(one => one.eval_config_id)).toEqual([configId, null]);
    expect(minted.map(one => one.description)).toEqual([described(applied), described(plain)]);

    // Check 2: the applied eval's inputs are the keys its instructions declare, whichever order the stored list
    // holds them in (the engine sorts a mapping's keys, so the flow does not pin an order). A key no source fills
    // has no kind and is labelled by the key itself; an ask-only key starts on its own kind with its kind's label
    // (services/run_asks.py _input_label). No input starts on audio: the step sends text only.
    const entry = minted[0];
    const byKey = (a: { key: string }, b: { key: string }) => a.key.localeCompare(b.key);
    expect([...entry.inputs].sort(byKey)).toEqual([
      { key: ASK_ONLY_KEY, label: ASK_ONLY_LABEL, kind: ASK_ONLY_KEY },
      { key: inputKey, label: inputKey, kind: null },
    ].sort(byKey));
    for (const input of entry.inputs) expect(input.kind).not.toBe('audio');

    // Check 3: the check takes the listed eval with the listed kinds. The wire body is pinned from
    // simulate/serializers/run_ask.py AskCheckRequestSerializer (selection, questions) and AskQuestionSerializer
    // (configured_eval {name, eval_config_id}, mapping), the same as run-ask-evaluation.spec.ts sends by name.
    const check = (mapping: Record<string, string>) => send<Check>('post', checkRoute(runId), {
      selection: { kind: 'calls', call_ids: [callId] },
      questions: [{ configured_eval: { name: entry.name, eval_config_id: entry.eval_config_id }, mapping }],
    });
    const mapping = Object.fromEntries(entry.inputs.map(input => [input.key, input.kind ?? FALLBACK_KIND]));
    const checked = await check(mapping);
    await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify(checked) });
    expect(checked.status).toBe(200);
    expect(checked.body).toMatchObject({ requested: 1, priced_by_use: [applied] });
    expect(checked.body.questions).toHaveLength(1);
    expect(checked.body.questions[0].name).toBe(applied);
    expect([...checked.body.questions[0].kinds].sort()).toEqual(Array.from(new Set(Object.values(mapping))).sort());
    // The listed tool_calls input reads tool calls the seeded call does not hold, so the call is not ready, and the
    // check says the launch would be refused for that, not for the mapping.
    expect(checked.body.questions[0].ready).toBe(0);
    expect(checked.body.refusal?.code).toBe('nothing_ready');
    // Every input reading the scenario the seeded call holds: the call is ready and nothing is refused.
    const onScenario = await check(Object.fromEntries(entry.inputs.map(input => [input.key, FALLBACK_KIND])));
    await testInfo.attach('check on scenario', { contentType: 'application/json', body: JSON.stringify(onScenario) });
    expect(onScenario.status).toBe(200);
    expect(onScenario.body).toMatchObject({ requested: 1, priced_by_use: [applied], refusal: null });
    expect(onScenario.body.questions[0].ready).toBe(1);

    // Check 4: an eval an ask cannot use is not listed, and the check says the same (ask_engine.py configured_eval,
    // eval_not_offered, 409 as run-ask-evaluation.spec.ts pins it). The list was read above, so the llm eval was
    // minted before it.
    expect(listing.body.evaluations.map(one => one.name)).not.toContain(refused);
    const refusal = await send<Refused>('post', checkRoute(runId), {
      selection: { kind: 'calls', call_ids: [callId] },
      questions: [{ configured_eval: { name: refused }, mapping: { [inputKey]: FALLBACK_KIND, [ASK_ONLY_KEY]: ASK_ONLY_KEY } }],
    });
    expect([refusal.status, refusal.body.code]).toEqual([409, 'eval_not_offered']);
  },
);
