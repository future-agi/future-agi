import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// API-level on purpose: the run's Evaluate tab (SIM-E2E-058) offers no saved evaluation to ask with yet, and this
// flow drives the routes that choice will call. Scope, read it before extending: the run has ONE saved call whose
// scenario it reads (kind "scenario"); checks 1-8 ask a configured evaluation chosen BY NAME, and checks 9-11
// bind a SimulateEvalConfig with carried runtime settings onto the run test, verify fingerprint refusals
// (missing fingerprints and stale fingerprint after config edit), and ask through its eval_config_id.
// This flow does NOT claim a verdict (its instructions put the input inside the JSON string, so the
// mock echo stays unreadable); reaching "answered" with a label and reason through the stack's
// mock model is covered by SIM-E2E-081 (run-ask-evaluation-answered.spec.ts). The close check here
// asserts only that the ask is closed, its counts add up, one result row exists for the call with
// origin "ask", and the run's own rows are unchanged. It does not assert which terminal state, cause or
// label closed the grading: a refused key and no network at all must give the same result here. What a mapped
// kind reads is covered by the backend tests (simulate/tests).
//
// Deliberate failures, one run per check, each perturbing the input side only (never a value the
// assertion also reads); each must fail on that check and no earlier one:
// 1. check with the mapping { <inputKey>: 'transcript' } (the call has no transcript): ready is 0, not 1.
// 2. send the mapping_kinds_sent request without its kinds: it answers 200, not 400.
// 3. replay the launch under a new launch_key: another ask is made (201, not 200).
// 4. launch a second ask under another key before reading the list: count 2, not 1.
// 5. create the offered template with choice_scores { Ja: 1, Nej: 0 }: the summary's labels are not Yes, No.
// 6. update the stored result's question_definition (psql-style UPDATE through probe.pg) before the read:
//    its eval_template_id is no longer the minted template's.
// 7. stop an unknown ask where the finished one is expected: 404, not 409.
// 8. update the call's eval_outputs between the copy and the launch: the unchanged check names it.
// 9. pass accepted.fingerprints: [staleFingerprint] on the no-fingerprints launch: it answers 201, not 400 fingerprints_required.
// 10. skip updating the SimulateEvalConfig before the stale-fingerprint launch: it answers 201, not 409 question_changed.
// 11. update the SimulateEvalConfig with model 'gpt-4o' instead of keeping 'gpt-4o-mini': applied_settings.model is not 'gpt-4o-mini'.

// Routes, pinned from simulate/urls.py (the ask routes and run-test eval-config routes), served under /simulate/.
const asks = (run: string) => `/simulate/v3/test-executions/${run}/asks/`;
const checkRoute = (run: string) => `${asks(run)}check/`;
const askRoute = (run: string, ask: string) => `${asks(run)}${ask}/`;
const stopRoute = (run: string, ask: string) => `${askRoute(run, ask)}stop/`;
const runEvalConfigs = (runTest: string) => `/simulate/run-tests/${runTest}/eval-configs/`;
const updateRunEvalConfig = (runTest: string, evalConfig: string) =>
  `${runEvalConfigs(runTest)}${evalConfig}/update/`;
// frontend/src/utils/axios.js endpoints, as catalog-result-types.spec.ts reaches create-v2.
const TEMPLATES = '/model-hub/eval-templates/';

// The states a grading can end in, pinned from simulate/services/ask_engine.py COUNTED_STATES (lines 153-160,
// the six counted states; "pending" is the one open state and is not terminal) with the values of
// simulate/models/eval_result_store.py SimulateEvalResult.State.
const TERMINAL_STATES = [
  'answered', 'unmeasured', 'not_applicable', 'grading_error', 'infrastructure_error', 'cancelled',
] as const;
// The limit of a configured eval's mapping, pinned from simulate/serializers/run_ask.py MAX_MAPPING_KEYS (50).
const MAX_MAPPING_KEYS = 50;
// The offered labels, pinned from the template's choice_scores below ({ Yes: 1, No: 0 }); the ask reads them in
// that order (ask_engine.py _labels_of).
const LABELS = ['Yes', 'No'];

interface Created { result: { id: string } }
interface AddedEvalConfigs { created_eval_configs: { id: string }[] }
interface Check {
  requested: number;
  answers: number;
  credits_estimate: number | null;
  priced_by_use: string[];
  refusal: { code: string; message: string } | null;
  questions: {
    name: string; kinds: string[]; ready: number; unmeasured: number; not_applicable: number; fingerprint: string;
  }[];
}
interface Counts {
  requested: number; answered: number; unmeasured: number; not_applicable: number; grading_error: number;
  infrastructure_error: number; cancelled: number; pending: number; calls_gone: number;
  rate: { answered: number; labels: Record<string, number> };
}
interface Summary {
  id: string; status: string; requested: number; pending: number;
  questions: {
    key: string; name: string; labels: string[]; kinds: string[]; counts: Counts;
    configured_eval: { name: string; eval_config_id: string | null; mapping: Record<string, string>; applied_settings: Record<string, unknown> | null } | null;
  }[];
}
interface Detail extends Summary {
  results: { call_execution_id: string; test_execution_id: string; question_key: string; state: string }[];
}
interface Refused { code: string; message: string }

test(
  'SIM-E2E-080: a person asks a saved evaluation about a finished run\'s saved call and reads the ask close',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-080',
      area: 'simulate',
      userGoal:
        'A person with a finished run asks a configured evaluation (chosen by name, and also through the run test\'s eval_config_id with carried runtime settings) about one of its saved calls, sees what the ask would read before it starts, launches it, reads the ask close, and the run\'s own results and the evaluation do not change. API-level: no screen offers a saved evaluation to ask with yet, so the flow drives its routes and does not claim what a screen shows. This flow does not claim a verdict (SIM-E2E-081 covers reaching answered through the mock model), so the close is asserted without its label.',
      steps: [
        'seed a finished run with one saved call (lib/simulate-seed.ts, seedHarnessEnvironment with a trial)',
        'create three evals through the endpoint the eval form uses: an agent eval with a Yes/No choice, an llm eval and a pass/fail agent eval',
        'read the run\'s call and run rows, the offered eval\'s row and the run test\'s eval config count, to compare after the ask',
        'check the eval, by name, on the one call',
        'send the refusals that need no model',
        'launch the ask without the accepted answers, then accepting what the check showed',
        'send the same launch again, then the same key with another mapping',
        'read the run\'s list of asks',
        'wait for the ask to close and read its detail',
        'stop the closed ask',
        'read the run\'s own rows, the eval and the config count again',
        'attach a SimulateEvalConfig with carried runtime settings to the run test, check it, and try to launch without fingerprints',
        'update the SimulateEvalConfig through the update endpoint and try to launch with the stale fingerprint',
        're-check the updated SimulateEvalConfig, launch with the fresh fingerprint, and read the list and closed detail',
      ],
      backendChecks: [
        'the check on the one call with the eval named answers 200: requested 1, answers 1, a question named by the eval reading scenario with ready 1 and unmeasured 0, priced by use holds the eval name, credits_estimate null, no refusal; it writes nothing (no simulate_ask row holds the eval id, no simulate_eval_result row exists for the call)',
        'a mapping beside kinds, an unknown key, a missing key and an invalid kind are each refused with 400 and their own code; the serializer\'s 400s are refused; an unknown eval name and a random eval_config_id are 404 not_found; an llm eval and a pass/fail agent eval are 409 eval_not_offered; none leaves an ask on the call or a result row behind',
        'launch without the accepted answers is refused with 400 answers_required; launch with them answers 201 with an id; the same body and launch_key again answers 200 with the same id and one simulate_ask row holds the key; the same key with another mapping is refused with 409 launch_key_reused',
        'the run\'s list of asks holds count 1 and the ask first, its question carrying the configured eval\'s name, a null eval_config_id, its mapping, and null applied_settings',
        'the ask reaches pending 0 and status finished; its question carries the eval\'s name, its labels (Yes, No) and kinds; its counts add up (requested 1, the six counted states sum to 1, nothing pending or gone) and its one row is the call\'s, question q1, in one of the terminal states',
        'in Postgres the simulate_ask row is finished and the one simulate_eval_result row for the call is that ask\'s, origin ask, in a terminal state, whose question_definition holds the eval\'s id and the mapping',
        'stopping the closed ask is refused with 409 ask_finished and its detail is unchanged',
        'after the stop, the call\'s status and eval_outputs, the run\'s status, the eval\'s row (config, model, choice_scores) and the run test\'s simulate_eval_config count still equal the copy read before the launch',
        'launching a config-backed ask without accepted.fingerprints is refused with 400 fingerprints_required and writes no ask row',
        'updating the run test\'s SimulateEvalConfig after check causes launch with the stale fingerprint to be refused with 409 question_changed and write no ask row',
        're-checking after the config edit yields a new fingerprint, and launching with it answers 201 and serves that eval_config_id and applied_settings (model gpt-4o-mini, agent_mode deep, check_internet true) on both list and closed detail',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // seedHarnessEnvironment ~60 s, three template creates ~15 s, about 45 API calls and Postgres reads at up to
    // 3 s (135 s), two EVAL_RESULT polls at 90 s each (180 s; no CDC-fed read), headroom 30 s.
    test.setTimeout(420_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const tpl = `e2e-ask59-eval-${suffix}`;
    const tplLlm = `e2e-ask59-llm-${suffix}`;
    const tplPassFail = `e2e-ask59-pf-${suffix}`;
    const inputKey = `e2e_input_${suffix.replace(/-/g, '_')}`;
    const verdict = `e2e-verdict-${suffix}`;
    const launchKey = randomUUID();

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, trial: true,
    });
    const runId = seed.testExecutionId!;
    const runTestId = seed.runTestId!;
    const callId = seed.callExecutionId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, runId, runTestId, callId, organizationId: actor.organizationId, launchKey, inputKey,
    }) });

    // The create-v2 body, pinned from model_hub/serializers/contracts.py EvalTemplateCreateV2RequestSerializer and
    // the view's agent branch (model_hub/views/separate_evals.py, eval_type "agent"); the call shape from
    // catalog-result-types.spec.ts. mode "quick" is one model call with no tools; the model is not a decision model
    // (ask_engine.py _is_decision_model refuses those); required_keys are the {{...}} of the instructions.
    const instructions = (name: string) =>
      `Reply with exactly this JSON: {"result": "Yes", "explanation": "${verdict} ${name} saw {{${inputKey}}}"}`;
    const offered = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
      name: tpl, eval_type: 'agent', mode: 'quick', output_type: 'deterministic', pass_threshold: 0.5,
      choice_scores: { Yes: 1, No: 0 }, model: 'gpt-4o', instructions: instructions('offered'),
      check_internet: false, error_localizer_enabled: false,
    })).result.id;
    // Not offered: an llm eval (the ask takes agent evals only) and a pass/fail agent eval (a choice answer only).
    const llm = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
      name: tplLlm, eval_type: 'llm', output_type: 'deterministic', pass_threshold: 0.5,
      choice_scores: { Yes: 1, No: 0 }, model: 'gpt-4o', instructions: instructions('llm'),
      check_internet: false, error_localizer_enabled: false,
    })).result.id;
    const passFail = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
      name: tplPassFail, eval_type: 'agent', mode: 'quick', output_type: 'pass_fail', pass_threshold: 0.5,
      model: 'gpt-4o', instructions: instructions('pass_fail'),
      check_internet: false, error_localizer_enabled: false,
    })).result.id;
    await testInfo.attach('templates', { contentType: 'application/json', body: JSON.stringify({
      templates: { offered, llm, passFail }, names: { tpl, tplLlm, tplPassFail },
    }) });

    const send = <T>(method: 'get' | 'post', path: string, data?: unknown) =>
      actor.api.request<T>(method, path, { data });
    const selection = { kind: 'calls', call_ids: [callId] };
    // The seeded call holds a scenario and no transcript, so the input reads the scenario. The wire body is pinned
    // from simulate/serializers/run_ask.py AskQuestionSerializer (configured_eval, mapping) and
    // AskCheckRequestSerializer / AskLaunchRequestSerializer (selection, questions, accepted, launch_key).
    const eval_ = (name: string, mapping: Record<string, string> = { [inputKey]: 'scenario' }) =>
      ({ configured_eval: { name }, mapping });
    const ask = (...questions: object[]) => ({ selection, questions });
    const asksHolding = async (token: string) => Number((await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_ask WHERE organization_id = $1 AND questions::text LIKE $2',
      [actor.organizationId, `%${token}%`]))[0].n);
    // Any ask on the seeded call, whichever template it holds (FrozenSelection.as_json keeps the call ids).
    const asksOnCall = async () => Number((await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_ask WHERE organization_id = $1 AND selection::text LIKE $2',
      [actor.organizationId, `%${callId}%`]))[0].n);
    const resultsOfCall = async () => Number((await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_eval_result WHERE call_execution_id = $1', [callId]))[0].n);
    // The run's own rows, as a person's results page reads them (simulate_call_execution and
    // simulate_test_execution), the offered eval's row, and the run test's eval configs (simulate_eval_config).
    // The ask writes none of them.
    const ownRows = async () => ({
      call: await probe.pg<{ id: string; status: string; eval_outputs: string }>(
        'SELECT id::text, status, eval_outputs::text AS eval_outputs FROM simulate_call_execution WHERE id = $1', [callId]),
      run: await probe.pg<{ id: string; status: string }>(
        'SELECT id::text, status FROM simulate_test_execution WHERE id = $1', [runId]),
      template: await probe.pg<{ id: string; name: string; model: string; config: string; choice_scores: string; deleted: boolean }>(
        'SELECT id::text, name, model, config::text AS config, choice_scores::text AS choice_scores, deleted FROM model_hub_evaltemplate WHERE id = $1',
        [offered]),
      configs: Number((await probe.pg<{ n: string }>(
        'SELECT count(*)::text AS n FROM simulate_eval_config WHERE run_test_id = $1', [runTestId]))[0].n),
    });

    const before = await ownRows();
    expect(before.call).toEqual([expect.objectContaining({ id: callId, status: 'completed' })]);
    expect(before.run).toEqual([{ id: runId, status: 'completed' }]);
    expect(before.template).toEqual([expect.objectContaining({ id: offered, name: tpl, model: 'gpt-4o', deleted: false })]);
    expect(await resultsOfCall()).toBe(0);

    // Check 1: the check on the one call (simulate/services/ask_selection.py check_before_launch,
    // run_asks.py check_run_ask; shape run_ask.py AskCheckResponseSerializer). It writes nothing. A configured eval
    // is priced by use: no credits estimate, and the TypeSafe key gate runs for typed questions only.
    const checked = await send<Check>('post', checkRoute(runId), ask(eval_(tpl)));
    await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify(checked) });
    expect(checked.status).toBe(200);
    expect(checked.body).toMatchObject({
      requested: 1, answers: 1, credits_estimate: null, priced_by_use: [tpl], refusal: null,
    });
    expect(checked.body.questions).toEqual([expect.objectContaining({
      name: tpl, kinds: ['scenario'], ready: 1, unmeasured: 0, not_applicable: 0,
    })]);
    expect(await asksHolding(offered)).toBe(0);
    expect(await resultsOfCall()).toBe(0);

    // Check 2: refusals that need no model. mapping_kinds_sent comes before any template lookup
    // (services/run_asks.py _one_definition); the mapping codes are ask_engine.py validate_mapping (unknown key
    // before missing key; audio is not a sendable kind, so it is mapping_kind_invalid); 400 or 404 or 409 as
    // views/run_asks.py _BAD_REQUEST and _refused decide; eval_not_offered is ask_engine.py configured_eval.
    const refusedWith = async (status: number, code: string, ...questions: object[]) => {
      const refused = await send<Refused>('post', checkRoute(runId), ask(...questions));
      expect([refused.status, refused.body.code]).toEqual([status, code]);
    };
    await refusedWith(400, 'mapping_kinds_sent', { ...eval_(tpl), kinds: ['scenario'] });
    await refusedWith(400, 'mapping_unknown_key', eval_(tpl, { [inputKey]: 'scenario', e2e_extra: 'scenario' }));
    await refusedWith(400, 'mapping_missing_key', eval_(tpl, {}));
    await refusedWith(400, 'mapping_kind_invalid', eval_(tpl, { [inputKey]: 'audio' }));
    await refusedWith(404, 'not_found', eval_(`${tpl}-nobody`));
    await refusedWith(404, 'not_found', { ...eval_(tpl), configured_eval: { name: tpl, eval_config_id: randomUUID() } });
    await refusedWith(409, 'eval_not_offered', eval_(tplLlm));
    await refusedWith(409, 'eval_not_offered', eval_(tplPassFail));
    // The serializer's 400s (run_ask.py AskQuestionSerializer, AskCheckRequestSerializer; unknown fields by
    // views/run_asks.py reject_unknown_fields): each is the one defect on an otherwise accepted request.
    const serializerRefusals: [string, unknown][] = [
      ['typed fields beside configured_eval', ask({ ...eval_(tpl), question: 'Does it?' })],
      ['labels beside configured_eval', ask({ ...eval_(tpl), labels: ['Yes', 'No'] })],
      ['configured_eval without mapping', ask({ configured_eval: { name: tpl } })],
      ['a mapping over the limit', ask(eval_(tpl, Object.fromEntries(
        Array.from({ length: MAX_MAPPING_KEYS + 1 }, (_, i) => [`e2e_key_${i}`, 'scenario']))))],
      ['mapping on a typed question', ask({ question: 'Does it?', kinds: ['scenario'], mapping: { [inputKey]: 'scenario' } })],
      ['neither a question nor configured_eval', ask({})],
      ['a kind outside the enum', ask({ question: 'Does it?', kinds: ['e2e-not-a-kind'] })],
      ['configured_eval without a name', ask({ configured_eval: {}, mapping: { [inputKey]: 'scenario' } })],
      ['an eval_config_id that is not a UUID', ask({
        configured_eval: { name: tpl, eval_config_id: 'e2e-not-a-uuid' }, mapping: { [inputKey]: 'scenario' } })],
      ['six questions', ask(...Array.from({ length: 6 }, () => eval_(tpl)))],
      ['an unknown top-level field', { ...ask(eval_(tpl)), e2e_unknown: true }],
    ];
    for (const [what, body] of serializerRefusals) {
      expect((await send('post', checkRoute(runId), body)).status, what).toBe(400);
    }
    // None of those refusals left an ask or an answer behind, for any of the three templates.
    expect(await asksHolding(offered)).toBe(0);
    expect(await asksOnCall()).toBe(0);
    expect(await resultsOfCall()).toBe(0);

    // Check 3: launch accepting what the check showed (run_ask.py AskLaunchRequestSerializer; a question priced by
    // use is held to accepted.answers, ask_engine.py launch_ask answers_required; run_asks.py earlier_launch and
    // launch_key_reused). The first launch leaves out the answers, under a key of its own that nothing keeps.
    const question = ask(eval_(tpl));
    const noAnswers = await send<Refused>('post', asks(runId), {
      ...question, launch_key: randomUUID(),
      accepted: { requested: checked.body.requested, credits_estimate: checked.body.credits_estimate },
    });
    expect([noAnswers.status, noAnswers.body.code]).toEqual([400, 'answers_required']);
    expect(await asksHolding(offered)).toBe(0);
    const body = {
      ...question, launch_key: launchKey,
      accepted: {
        requested: checked.body.requested, credits_estimate: checked.body.credits_estimate, answers: checked.body.answers,
      },
    };
    const launched = await send<{ id: string; status: string }>('post', asks(runId), body);
    expect(launched.status).toBe(201);
    const askId = launched.body.id;
    await testInfo.attach('asked', { contentType: 'application/json', body: JSON.stringify({ askId, launchKey }) });
    const replayed = await send<{ id: string }>('post', asks(runId), body);
    expect([replayed.status, replayed.body.id]).toEqual([200, askId]);
    expect(await probe.pg<{ id: string }>(
      'SELECT id::text FROM simulate_ask WHERE organization_id = $1 AND launch_key = $2::uuid',
      [actor.organizationId, launchKey])).toEqual([{ id: askId }]);
    const reused = await send<Refused>('post', asks(runId), {
      ...body, ...ask(eval_(tpl, { [inputKey]: 'transcript' })),
    });
    expect([reused.status, reused.body.code]).toEqual([409, 'launch_key_reused']);

    // Check 4: the run's list of asks (run_ask.py AskListResponseSerializer, newest first; the question's
    // configured_eval is AskConfiguredEvalSummarySerializer, with null eval_config_id and applied_settings as the eval was chosen by name).
    const listed = await send<{ count: number; results: Summary[] }>('get', asks(runId));
    expect(listed.status).toBe(200);
    expect(listed.body.count).toBe(1);
    expect(listed.body.results.map(one => one.id)).toEqual([askId]);
    expect(listed.body.results[0].questions).toEqual([expect.objectContaining({
      key: 'q1', name: tpl, configured_eval: { name: tpl, eval_config_id: null, mapping: { [inputKey]: 'scenario' }, applied_settings: null },
    })]);

    // Check 5: wait for pending 0 and the ask no longer running together (a stopped ask keeps landing rows, so the
    // status alone is not the end), then read the detail (AskDetailResponseSerializer). Which terminal state closes
    // the grading is not asserted here (SIM-E2E-081 asserts answered, label and reason).
    let detail: Detail | undefined;
    await expect.poll(async () => {
      const read = await send<Detail>('get', askRoute(runId, askId));
      expect(read.status).toBe(200);
      detail = read.body;
      return detail.pending === 0 && detail.status !== 'running';
    }, POLL.EVAL_RESULT).toBe(true);
    await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify(detail) });
    const closed = detail!;
    expect(closed).toMatchObject({ id: askId, status: 'finished', requested: 1, pending: 0 });
    expect(closed.questions).toEqual([expect.objectContaining({
      key: 'q1', name: tpl, labels: LABELS, kinds: ['scenario'],
    })]);
    const counts = closed.questions[0].counts;
    expect(counts).toMatchObject({ requested: 1, pending: 0, calls_gone: 0 });
    // The counts add up: the one call is in exactly one terminal state.
    expect(TERMINAL_STATES.reduce((sum, state) => sum + counts[state], 0)).toBe(1);
    expect(closed.results).toHaveLength(1);
    expect(closed.results[0]).toMatchObject({ call_execution_id: callId, test_execution_id: runId, question_key: 'q1' });
    expect(TERMINAL_STATES).toContain(closed.results[0].state);

    // Check 6: storage. The ask row finished and its one result row is the call's, origin ask, in a terminal
    // state; its question_definition keeps the eval's id and the mapping as launched (ask_engine.py Definition,
    // as_question: eval_template_id, inputs).
    expect(await probe.pg<{ id: string; status: string }>(
      'SELECT id::text, status FROM simulate_ask WHERE organization_id = $1 AND launch_key = $2::uuid',
      [actor.organizationId, launchKey])).toEqual([{ id: askId, status: 'finished' }]);
    const stored = await probe.pg<{
      ask_id: string; call_execution_id: string; question_key: string; state: string; origin: string; template_id: string;
      inputs: unknown;
    }>(
      `SELECT ask_id::text, call_execution_id::text, question_key, state, origin,
              question_definition->>'eval_template_id' AS template_id, question_definition->'inputs' AS inputs
         FROM simulate_eval_result WHERE call_execution_id = $1`, [callId]);
    expect(stored).toEqual([expect.objectContaining({
      ask_id: askId, call_execution_id: callId, question_key: 'q1', origin: 'ask', template_id: offered,
      inputs: [[inputKey, 'scenario']],
    })]);
    expect(TERMINAL_STATES).toContain(stored[0].state);

    // Check 7: a finished ask cannot be stopped (views/run_asks.py RunAskStopView: 409 ask_finished).
    const stopped = await send<Refused>('post', stopRoute(runId, askId), {});
    expect([stopped.status, stopped.body.code]).toEqual([409, 'ask_finished']);
    expect((await send<Detail>('get', askRoute(runId, askId))).body).toEqual(closed);

    // Check 8: the run's own rows, the eval's row and the run test's config count, read again after the stop,
    // equal the copy read before the launch: neither the ask nor the refused stop changed them.
    expect(await ownRows()).toEqual(before);

    // Check 9: bind a SimulateEvalConfig with carried runtime settings onto the run test
    // (simulate/serializers/requests/run_test_evals.py AddEvalConfigsRequestSerializer), check through its
    // eval_config_id, and confirm launch without accepted.fingerprints is refused with 400 fingerprints_required.
    const added = await actor.api.post<AddedEvalConfigs>(runEvalConfigs(runTestId), {
      evaluations_config: [{
        template_id: offered,
        name: tpl,
        model: 'gpt-4o-mini',
        config: { run_config: { agent_mode: 'quick', check_internet: false } },
      }],
    });
    const evalConfigId = added.created_eval_configs[0].id;
    await testInfo.attach('eval-config', { contentType: 'application/json', body: JSON.stringify({ evalConfigId }) });

    const configQuestion = ask({
      configured_eval: { name: tpl, eval_config_id: evalConfigId },
      mapping: { [inputKey]: 'scenario' },
    });
    const initialConfigChecked = await send<Check>('post', checkRoute(runId), configQuestion);
    expect(initialConfigChecked.status).toBe(200);
    expect(initialConfigChecked.body.refusal).toBeNull();
    const staleFingerprint = initialConfigChecked.body.questions[0].fingerprint;
    expect(staleFingerprint).toMatch(/^[0-9a-f]{64}$/);

    const missingFingerprints = await send<Refused>('post', asks(runId), {
      ...configQuestion,
      launch_key: randomUUID(),
      accepted: {
        requested: initialConfigChecked.body.requested,
        credits_estimate: initialConfigChecked.body.credits_estimate,
        answers: initialConfigChecked.body.answers,
      },
    });
    expect([missingFingerprints.status, missingFingerprints.body.code]).toEqual([400, 'fingerprints_required']);
    expect(await asksOnCall()).toBe(1);

    // Check 10: edit the SimulateEvalConfig through UpdateEvalConfigView (run: false) after check; launching with
    // the stale fingerprint is refused with 409 question_changed and leaves no ask row behind.
    await actor.api.post(updateRunEvalConfig(runTestId, evalConfigId), {
      config: { run_config: { agent_mode: 'deep', check_internet: true } },
      run: false,
    });
    const staleConfigLaunch = await send<Refused>('post', asks(runId), {
      ...configQuestion,
      launch_key: randomUUID(),
      accepted: {
        requested: initialConfigChecked.body.requested,
        credits_estimate: initialConfigChecked.body.credits_estimate,
        answers: initialConfigChecked.body.answers,
        fingerprints: [staleFingerprint],
      },
    });
    expect([staleConfigLaunch.status, staleConfigLaunch.body.code]).toEqual([409, 'question_changed']);
    expect(await asksOnCall()).toBe(1);

    // Check 11: re-check after the config edit to obtain the fresh fingerprint, launch with it, and verify both
    // list and closed detail serve eval_config_id together with applied_settings.
    const configChecked = await send<Check>('post', checkRoute(runId), configQuestion);
    expect(configChecked.status).toBe(200);
    expect(configChecked.body.refusal).toBeNull();
    const configFingerprint = configChecked.body.questions[0].fingerprint;
    expect(configFingerprint).toMatch(/^[0-9a-f]{64}$/);
    expect(configFingerprint).not.toBe(staleFingerprint);

    const configLaunchKey = randomUUID();
    const configLaunched = await send<{ id: string; status: string }>('post', asks(runId), {
      ...configQuestion,
      launch_key: configLaunchKey,
      accepted: {
        requested: configChecked.body.requested,
        credits_estimate: configChecked.body.credits_estimate,
        answers: configChecked.body.answers,
        fingerprints: [configFingerprint],
      },
    });
    expect(configLaunched.status).toBe(201);
    const configAskId = configLaunched.body.id;

    const expectedConfigSummary = {
      name: tpl,
      eval_config_id: evalConfigId,
      mapping: { [inputKey]: 'scenario' },
      applied_settings: { model: 'gpt-4o-mini', agent_mode: 'deep', check_internet: true },
    };
    const listedWithConfig = await send<{ count: number; results: Summary[] }>('get', asks(runId));
    expect(listedWithConfig.status).toBe(200);
    expect(listedWithConfig.body.count).toBe(2);
    expect(listedWithConfig.body.results[0].id).toBe(configAskId);
    expect(listedWithConfig.body.results[0].questions).toEqual([expect.objectContaining({
      key: 'q1', name: tpl, configured_eval: expectedConfigSummary,
    })]);

    let configDetail: Detail | undefined;
    await expect.poll(async () => {
      const read = await send<Detail>('get', askRoute(runId, configAskId));
      expect(read.status).toBe(200);
      configDetail = read.body;
      return configDetail.pending === 0 && configDetail.status !== 'running';
    }, POLL.EVAL_RESULT).toBe(true);
    expect(configDetail!.questions).toEqual([expect.objectContaining({
      key: 'q1', name: tpl, configured_eval: expectedConfigSummary,
    })]);
  },
);
