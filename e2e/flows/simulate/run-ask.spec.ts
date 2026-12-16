import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import type { TestActor } from '../../lib/provisioning';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// API-level on purpose: a run's Evaluate tab has no screen yet, and this flow drives the routes it will
// call. Scope, read it before extending: the run has ONE saved call and the question reads its scenario
// (kind "scenario"), so what this flow does not prove is the transcript read, a No answer, an unticked
// call and an unmeasured call. Those are covered by the backend tests (simulate/tests, the ask's check,
// launch, stop and grading files) and will be covered by the Evaluate tab's browser flow.
//
// The mock answers the decision model with its first label unless the call's evidence holds the marker
// e2e-decision:pass (e2e/stack/mock-llm/server.mjs decisions(): matched against the grader's state, the
// evidence only). A typed question goes into the grader's questions, not its state, and the seeded
// scenario holds no marker, so the one answer is "Yes" and nothing here can make it "No": the answer value
// is written out, but this flow cannot show it is not just the default.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. check with kinds ["transcript"]: the call has no transcript, so ready is 0, not 1.
// 2. send five questions in the over-limit request: it is not refused with 400.
// 3. replay the launch under a new launch_key: another ask is made, so the id differs and the list holds two.
// 4. launch two asks under different keys before reading the list: count 2.
// 5. update the call's eval_outputs between the copy and the launch (psql): the unchanged check names it.
// 6. stop an unknown ask where the finished one is expected: 404, not 409.

// Routes, pinned from simulate/urls.py (the ask routes), served under /simulate/.
const asks = (run: string) => `/simulate/v3/test-executions/${run}/asks/`;
const checkRoute = (run: string) => `${asks(run)}check/`;
const askRoute = (run: string, ask: string) => `${asks(run)}${ask}/`;
const stopRoute = (run: string, ask: string) => `${askRoute(run, ask)}stop/`;
// src/utils/axios.js endpoints.develop.apiKey.status / .create, as OBS-E2E-065 uses them.
const PROVIDER_STATUS = '/model-hub/develops/provider-status/';
const API_KEYS = '/model-hub/api-keys/';
// The body AI Providers posts for a first TypeSafe key (captured in OBS-E2E-065's flow).
// e2e/stack/mock-llm/server.mjs accepts this TypeSafe key only.
const TYPESAFE_KEY_BODY = { provider: 'typesafe', key: 'e2e-decision-typesafe-key', has_key: false };

// Limits, pinned from simulate/serializers/run_ask.py and simulate/services/ask_selection.py at 0b1834d4f7:
// at most 5 questions (MAX_QUESTIONS), 500 call ids (MAX_CALLS), 2,000 characters a question
// (ask_engine.MAX_QUESTION_LENGTH).
const MAX_QUESTIONS = 5;
const MAX_CALLS = 500;
const MAX_QUESTION_LENGTH = 2000;

interface ProviderStatus { result: { providers: { provider: string; has_key: boolean }[] } }
interface Check {
  requested: number;
  answers: number;
  credits_estimate: number | null;
  refusal: { code: string; message: string } | null;
  questions: { name: string; kinds: string[]; ready: number; unmeasured: number; not_applicable: number }[];
}
interface Counts {
  requested: number; answered: number; unmeasured: number; not_applicable: number; grading_error: number;
  infrastructure_error: number; cancelled: number; pending: number; calls_gone: number;
  rate: { answered: number; labels: Record<string, number> };
}
interface Summary {
  id: string; status: string; requested: number; pending: number;
  questions: { key: string; name: string; labels: string[]; kinds: string[]; counts: Counts }[];
}
interface Detail extends Summary {
  results: { call_execution_id: string; test_execution_id: string; question_key: string; state: string; answer: string | null }[];
}
interface Refused { code: string; message: string }

/** Saves the org's TypeSafe key the way AI Providers does, only if its status shows none. */
async function ensureTypesafeKey(actor: TestActor): Promise<void> {
  const typesafe = async () => (await actor.api.get<ProviderStatus>(PROVIDER_STATUS))
    .result.providers.filter(p => p.provider === TYPESAFE_KEY_BODY.provider);
  if (!(await typesafe())[0]?.has_key) await actor.api.post(API_KEYS, TYPESAFE_KEY_BODY);
  expect(await typesafe()).toEqual([expect.objectContaining({ has_key: true })]);
}

test(
  'SIM-E2E-056: a person asks a typed question about a finished run\'s saved call and reads the answer',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-056',
      area: 'simulate',
      userGoal:
        'A person with a finished run asks a typed question about one of its saved calls, sees what the ask would read before it starts, launches it, reads the answer, and the run\'s own results do not change. The question reads the call\'s scenario; the transcript read, a No answer, unticked calls and unmeasured calls are covered by backend tests and will be covered by the Evaluate tab\'s browser flow.',
      steps: [
        'seed a finished run with one saved call (lib/simulate-seed.ts, seedHarnessEnvironment with a trial)',
        'save the org TypeSafe key through the endpoint AI Providers uses, only if its status shows none',
        'read the run\'s call and run rows, to compare after the ask',
        'check a typed question on the one call',
        'send the refusals that need no model',
        'launch the ask, accepting what the check showed',
        'send the same launch again, then the same key with another question',
        'read the run\'s list of asks',
        'wait for the ask to finish and read its detail',
        'stop the finished ask',
        'read the run\'s own rows again',
      ],
      backendChecks: [
        'the check on the one call answers 200: requested 1, ready 1, unmeasured 0, no refusal; it writes nothing (no simulate_ask row holds the minted question, no simulate_eval_result row exists for the call)',
        'six questions, 501 call ids, a 2,001-character question, a question with {{ and the audio kind are each refused with 400; a wrong accepted.requested is refused with 409 selection_changed; an unknown run and an unknown ask are 404',
        'launch answers 201 with an id; the same body and launch_key again answers 200 with the same id and one simulate_ask row holds the key; the same key with another question is refused with 409 launch_key_reused',
        'the run\'s list of asks holds count 1 and the ask first',
        'the detail reaches pending 0 and status finished with counts requested 1, answered 1 and every other count 0, and its one row answers Yes',
        'in Postgres the simulate_ask row is finished and holds one simulate_eval_result row for the call, answered Yes',
        'stopping the finished ask is refused with 409 ask_finished and its detail is unchanged',
        'after the stop, the call\'s status and eval_outputs and the run\'s status still equal the copy read before the launch',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // seedHarnessEnvironment ~60 s, the key save ~15 s, EVAL_RESULT 90 s, about 25 API calls and Postgres
    // reads at up to 3 s (75 s), headroom 60 s.
    test.setTimeout(300_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const question = `Does the scenario of this call read as e2e-ask56-${suffix}?`;
    const otherQuestion = `Does the scenario of this call read as e2e-ask56-other-${suffix}?`;
    const launchKey = randomUUID();
    const unknown = randomUUID();

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, trial: true,
    });
    const runId = seed.testExecutionId!;
    const callId = seed.callExecutionId!;
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      suffix, runId, callId, organizationId: actor.organizationId, launchKey,
    }) });

    await ensureTypesafeKey(actor);

    const send = <T>(method: 'get' | 'post', path: string, data?: unknown) =>
      actor.api.request<T>(method, path, { data });
    const selection = { kind: 'calls', call_ids: [callId] };
    const ask = (text: string) => ({ selection, questions: [{ question: text, kinds: ['scenario'] }] });
    const asksHolding = async (token: string) => Number((await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_ask WHERE organization_id = $1 AND questions::text LIKE $2',
      [actor.organizationId, `%${token}%`]))[0].n);
    const resultsOfCall = async () => Number((await probe.pg<{ n: string }>(
      'SELECT count(*)::text AS n FROM simulate_eval_result WHERE call_execution_id = $1', [callId]))[0].n);
    // The run's own rows, as a person's results page reads them (simulate_call_execution and
    // simulate_test_execution). The ask writes none of them.
    const ownRows = async () => ({
      call: await probe.pg<{ id: string; status: string; eval_outputs: string }>(
        'SELECT id::text, status, eval_outputs::text AS eval_outputs FROM simulate_call_execution WHERE id = $1', [callId]),
      run: await probe.pg<{ id: string; status: string }>(
        'SELECT id::text, status FROM simulate_test_execution WHERE id = $1', [runId]),
    });

    const before = await ownRows();
    expect(before.call).toEqual([expect.objectContaining({ id: callId, status: 'completed' })]);
    expect(before.run).toEqual([{ id: runId, status: 'completed' }]);
    expect(await resultsOfCall()).toBe(0);

    // Check 1: the check on the one call (simulate/services/ask_selection.py check_before_launch,
    // run_asks.py check_run_ask; shape run_ask.py AskCheckResponseSerializer). It writes nothing.
    const checked = await send<Check>('post', checkRoute(runId), ask(question));
    await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify(checked) });
    expect(checked.status).toBe(200);
    expect(checked.body).toMatchObject({ requested: 1, answers: 1, refusal: null });
    expect(checked.body.questions).toEqual([expect.objectContaining({
      name: question, kinds: ['scenario'], ready: 1, unmeasured: 0, not_applicable: 0,
    })]);
    expect(await asksHolding(`e2e-ask56-${suffix}`)).toBe(0);
    expect(await resultsOfCall()).toBe(0);

    // Check 2: refusals that need no model. Questions and call ids over the serializer's limits are 400
    // (run_ask.py AskCheckRequestSerializer, AskSelectionSerializer); a question with template marks and
    // the audio kind are the service's own 400 (ask_engine.py typed_question: question_invalid,
    // audio_unsupported); a changed selection is 409 selection_changed (run_asks.py launch_run_ask);
    // an unknown run or ask is 404 (views/run_asks.py).
    const oneQuestion = { question, kinds: ['scenario'] };
    expect((await send('post', checkRoute(runId), {
      selection, questions: Array.from({ length: MAX_QUESTIONS + 1 }, () => oneQuestion),
    })).status).toBe(400);
    expect((await send('post', checkRoute(runId), {
      selection: { kind: 'calls', call_ids: Array.from({ length: MAX_CALLS + 1 }, () => randomUUID()) },
      questions: [oneQuestion],
    })).status).toBe(400);
    expect((await send('post', checkRoute(runId), ask('x'.repeat(MAX_QUESTION_LENGTH + 1)))).status).toBe(400);
    const marked = await send<Refused>('post', checkRoute(runId), ask(`${question} {{scenario}}`));
    expect([marked.status, marked.body.code]).toEqual([400, 'question_invalid']);
    const audio = await send<Refused>('post', checkRoute(runId), {
      selection, questions: [{ question, kinds: ['audio'] }],
    });
    expect([audio.status, audio.body.code]).toEqual([400, 'audio_unsupported']);
    const changed = await send<Refused>('post', asks(runId), {
      ...ask(question), launch_key: randomUUID(),
      accepted: { requested: checked.body.requested + 1, credits_estimate: checked.body.credits_estimate },
    });
    expect([changed.status, changed.body.code]).toEqual([409, 'selection_changed']);
    expect((await send('post', checkRoute(unknown), ask(question))).status).toBe(404);
    expect((await send('get', askRoute(runId, unknown))).status).toBe(404);
    expect((await send('post', stopRoute(runId, unknown), {})).status).toBe(404);
    // None of those refusals left an ask or an answer behind.
    expect(await asksHolding(`e2e-ask56-${suffix}`)).toBe(0);
    expect(await resultsOfCall()).toBe(0);

    // Check 3: launch accepting what the check showed (run_ask.py AskLaunchRequestSerializer: accepted
    // and launch_key; run_asks.py earlier_launch and launch_key_reused).
    const body = {
      ...ask(question), launch_key: launchKey,
      accepted: { requested: checked.body.requested, credits_estimate: checked.body.credits_estimate },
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
    const reused = await send<Refused>('post', asks(runId), { ...body, ...ask(otherQuestion) });
    expect([reused.status, reused.body.code]).toEqual([409, 'launch_key_reused']);
    expect(await asksHolding(`e2e-ask56-other-${suffix}`)).toBe(0);

    // Check 4: the run's list of asks (run_ask.py AskListResponseSerializer, newest first).
    const listed = await send<{ count: number; results: { id: string }[] }>('get', asks(runId));
    expect(listed.status).toBe(200);
    expect(listed.body.count).toBe(1);
    expect(listed.body.results.map(one => one.id)).toEqual([askId]);

    // Check 5: wait for pending 0 and status finished together (a stopped ask keeps landing rows, so the
    // status alone is not the end), then read the detail (AskDetailResponseSerializer).
    let detail: Detail | undefined;
    await expect.poll(async () => {
      const read = await send<Detail>('get', askRoute(runId, askId));
      expect(read.status).toBe(200);
      detail = read.body;
      return `${detail.status}/${detail.pending}`;
    }, POLL.EVAL_RESULT).toBe('finished/0');
    await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify(detail) });
    const finished = detail!;
    expect(finished).toMatchObject({ id: askId, status: 'finished', requested: 1, pending: 0 });
    expect(finished.questions).toEqual([expect.objectContaining({
      key: 'q1', name: question, labels: ['Yes', 'No'], kinds: ['scenario'],
    })]);
    const counts: Counts = {
      requested: 1, answered: 1, unmeasured: 0, not_applicable: 0, grading_error: 0,
      infrastructure_error: 0, cancelled: 0, pending: 0, calls_gone: 0,
      rate: { answered: 1, labels: { Yes: 1 } },
    };
    expect(finished.questions[0].counts).toEqual(counts);
    // Written out: the mock answers the first label, Yes, as no marker is in the evidence.
    expect(finished.results).toHaveLength(1);
    expect(finished.results[0]).toMatchObject({
      call_execution_id: callId, test_execution_id: runId, question_key: 'q1', state: 'answered', answer: 'Yes',
    });

    // Check 6: storage. The ask row finished and its one result row is the call's, answered Yes. (The
    // call's and the run's own rows are compared with the copy read before the launch at the end, after
    // the stop is refused.)
    expect(await probe.pg<{ id: string; status: string }>(
      'SELECT id::text, status FROM simulate_ask WHERE organization_id = $1 AND launch_key = $2::uuid',
      [actor.organizationId, launchKey])).toEqual([{ id: askId, status: 'finished' }]);
    expect(await probe.pg(
      `SELECT call_execution_id::text, question_key, state, label, origin FROM simulate_eval_result
        WHERE call_execution_id = $1`, [callId])).toEqual([{
      call_execution_id: callId, question_key: 'q1', state: 'answered', label: 'Yes', origin: 'ask',
    }]);

    // Check 7: a finished ask cannot be stopped (views/run_asks.py RunAskStopView: 409 ask_finished).
    const stopped = await send<Refused>('post', stopRoute(runId, askId), {});
    expect([stopped.status, stopped.body.code]).toEqual([409, 'ask_finished']);
    expect((await send<Detail>('get', askRoute(runId, askId))).body).toEqual(finished);
    // Check 8: the run's own rows, read again after the stop, equal the copy read before the launch:
    // neither the ask nor the refused stop changed them.
    expect(await ownRows()).toEqual(before);
  },
);
