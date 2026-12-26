import { randomUUID } from 'node:crypto';
import { test, expect } from '../../lib/fixtures';
import { POLL } from '../../lib/state-probe';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';

// API-level on purpose: the run's Evaluate tab (SIM-E2E-058) offers no saved evaluation to ask with yet, and this
// flow drives the routes that choice will call. Companion to SIM-E2E-059 (which covers check/launch refusals,
// replay, stop and unchanged rows without claiming a verdict): this flow proves that an ask of a saved agent
// evaluation (gpt-4o, reading kind "scenario" of one seeded call) grades through the stack's mock model and
// reaches "answered" with label "Yes" and the minted verdict string in the stored reason.
//
// Input placement matters: the ask sends the call's scenario as JSON text and substitutes {{<key>}} into
// the instructions without escaping quotes. Placing {{<key>}} inside the JSON explanation string breaks
// JSON parsing; keeping it outside the JSON object lets the evaluator extract the reply from the mock's
// echo.
//
// Deliberate failures, one run per perturbation, each perturbing the input side only (except item 6,
// which edits the stored Postgres row through SQL after the API detail read, so only Check 5 can fail;
// no item edits verdict or the created template id, which both the input and the assertions use); each
// must fail on its target check and no earlier one:
// 1. (Check 1) check with the mapping { <inputKey>: 'transcript' } (the call has no transcript):
//    ready is 0, not 1.
// 2. (Check 2) launch with accepted.answers = checked.body.answers + 1: refused with
//    409 answers_changed, not 201.
// 3. (Check 3) skip the OpenAI key save (or point AGENT_EVAL_DIRECT_PROVIDER_URLS in
//    e2e/stack/backend/settings_e2e.py away from the mock) so grading has no key or misses the mock:
//    the ask closes with counts.grading_error 1 and counts.answered 0, not answered 1.
// 4. (Check 3) put "result": "No" in the template instructions: counts.rate.labels is { No: 1 },
//    not { Yes: 1 }.
// 5. (Check 4) put "explanation": "other-verdict" in the template instructions without changing
//    verdict: Check 3 still passes (answered 1, Yes), and Check 4 fails because the detail row's
//    reason lacks verdict.
// 6. (Check 5) update the stored simulate_eval_result row's question_definition (or reason) via SQL
//    after the detail read and before the Postgres read: Check 5 fails on template_id (or reason).

// Routes, pinned from simulate/urls.py (the ask routes), served under /simulate/.
const asks = (run: string) => `/simulate/v3/test-executions/${run}/asks/`;
const checkRoute = (run: string) => `${asks(run)}check/`;
const askRoute = (run: string, ask: string) => `${asks(run)}${ask}/`;
// frontend/src/utils/axios.js endpoints, as catalog-result-types.spec.ts reaches create-v2.
const TEMPLATES = '/model-hub/eval-templates/';
// src/utils/axios.js endpoints.develop.apiKey.create, the route AI Providers saves a key through.
const API_KEYS = '/model-hub/api-keys/';
// A synthetic OpenAI key, the value flows/evals/decision-model-connections.spec.ts saves; mock-llm's
// /v1/chat/completions reads no key.
const OPENAI_KEY_BODY = { provider: 'openai', key: 'e2e-decision-openai-key' };

// The offered labels, pinned from the template's choice_scores below ({ Yes: 1, No: 0 }); the ask reads
// them in that order (simulate/services/ask_engine.py _labels_of).
const LABELS = ['Yes', 'No'];

interface Created { result: { id: string } }
interface Check {
  requested: number;
  answers: number;
  credits_estimate: number | null;
  priced_by_use: string[];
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
  questions: {
    key: string; name: string; labels: string[]; kinds: string[]; counts: Counts;
    configured_eval: {
      name: string; eval_config_id: string | null; mapping: Record<string, string>;
      applied_settings: Record<string, unknown> | null;
    } | null;
  }[];
}
interface ResultRow {
  call_execution_id: string;
  test_execution_id: string;
  question_key: string;
  state: string;
  cause: string;
  answer: string | null;
  reason: string | null;
}
interface Detail extends Summary {
  results: ResultRow[];
}

test(
  'SIM-E2E-081: an ask of an agent evaluation about a finished run\'s saved call reaches answered',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-081',
      area: 'simulate',
      userGoal:
        'A person with a finished run asks a saved agent evaluation about one of its saved calls, launches it, and reads the answered Yes verdict and explanation produced through the mock model. API-level: no screen offers a saved evaluation to ask with yet, so the flow drives its routes and does not claim what a screen shows.',
      steps: [
        'seed a finished run with one saved call (lib/simulate-seed.ts, seedHarnessEnvironment with a trial)',
        'save a synthetic OpenAI key for the organization, which the evaluator\'s direct-provider path sends',
        'create a Yes/No agent evaluation template through create-v2 with the input placeholder outside the JSON reply',
        'check the evaluation by name on the seeded call',
        'launch the ask accepting what the check showed',
        'wait for the ask to close and read its detail and stored result row',
      ],
      backendChecks: [
        'the check answers 200 with requested 1, answers 1, ready 1, unmeasured 0, not_applicable 0, kinds ["scenario"], priced_by_use holding the evaluation name, credits_estimate null, and no refusal',
        'the launch answers 201 with a UUID ask id',
        'the ask closes with status finished, pending 0, question q1 carrying the evaluation name, labels (Yes, No), kinds and configured_eval mapping, counts.answered 1, every other terminal count 0, and rate { answered: 1, labels: { Yes: 1 } }',
        'the detail result row for the call has state answered, empty cause, answer Yes, and reason containing the minted verdict string',
        'in Postgres simulate_ask is finished and the one simulate_eval_result row for the call is that ask\'s, with origin ask, state answered, empty cause, label Yes, template_id equal to the created template, inputs [[inputKey, "scenario"]], and reason containing the minted verdict string',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // seedHarnessEnvironment ~60 s, template create ~5 s, API and Postgres reads ~15 s,
    // POLL.EVAL_RESULT 90 s (the ask's close; no CDC-fed read), headroom 70 s.
    test.setTimeout(240_000);
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const tpl = `e2e-ask68-eval-${suffix}`;
    const inputKey = `e2e_input_${suffix.replace(/-/g, '_')}`;
    const verdict = `e2e-verdict-${suffix}`;
    const launchKey = randomUUID();

    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, trial: true,
    });
    const runId = seed.testExecutionId!;
    const runTestId = seed.runTestId!;
    const callId = seed.callExecutionId!;
    await testInfo.attach('seeded', {
      contentType: 'application/json',
      body: JSON.stringify({
        suffix, runId, runTestId, callId, organizationId: actor.organizationId, launchKey, inputKey, verdict,
      }),
    });

    // The direct-provider path the agent evaluator takes on this unlicensed stack sends the
    // organization's saved OpenAI key (ee/evals/llm/agent_evaluator/evaluator.py
    // _resolve_direct_provider_client_kwargs); the E2E image points that path at mock-llm
    // (e2e/stack/backend/settings_e2e.py AGENT_EVAL_DIRECT_PROVIDER_URLS). Save a synthetic key at the
    // actor's scope through the AI Providers route, and remove it after, so later flows in this worker
    // still find no OpenAI key.
    const keyId = (await actor.api.post<Created>(API_KEYS, OPENAI_KEY_BODY)).result.id;
    try {
      // The create-v2 body, pinned from model_hub/serializers/contracts.py EvalTemplateCreateV2RequestSerializer
      // and model_hub/views/separate_evals.py (agent branch). Keep the input placeholder outside the JSON so
      // unescaped quotes in the substituted scenario JSON cannot break reply parsing.
      const instructions = `Reply with exactly this JSON: {"result": "Yes", "explanation": "${verdict}"} Input: {{${inputKey}}}`;
      const offered = (await actor.api.post<Created>(`${TEMPLATES}create-v2/`, {
        name: tpl, eval_type: 'agent', mode: 'quick', output_type: 'deterministic', pass_threshold: 0.5,
        choice_scores: { Yes: 1, No: 0 }, model: 'gpt-4o', instructions,
        check_internet: false, error_localizer_enabled: false,
      })).result.id;
      await testInfo.attach('template', {
        contentType: 'application/json',
        body: JSON.stringify({ templateId: offered, tpl }),
      });

      const send = <T>(method: 'get' | 'post', path: string, data?: unknown) =>
        actor.api.request<T>(method, path, { data });
      const selection = { kind: 'calls', call_ids: [callId] };
      // Wire body pinned from simulate/serializers/run_ask.py AskQuestionSerializer,
      // AskCheckRequestSerializer and AskLaunchRequestSerializer.
      const question = {
        selection,
        questions: [{ configured_eval: { name: tpl }, mapping: { [inputKey]: 'scenario' } }],
      };

      // Check 1: pre-launch check on the one seeded call.
      const checked = await send<Check>('post', checkRoute(runId), question);
      await testInfo.attach('check', { contentType: 'application/json', body: JSON.stringify(checked) });
      expect(checked.status).toBe(200);
      expect(checked.body).toMatchObject({
        requested: 1, answers: 1, credits_estimate: null, priced_by_use: [tpl], refusal: null,
      });
      expect(checked.body.questions).toEqual([expect.objectContaining({
        name: tpl, kinds: ['scenario'], ready: 1, unmeasured: 0, not_applicable: 0,
      })]);

      // Check 2: launch accepting what the check showed.
      const launched = await send<{ id: string; status: string }>('post', asks(runId), {
        ...question,
        launch_key: launchKey,
        accepted: {
          requested: checked.body.requested,
          credits_estimate: checked.body.credits_estimate,
          answers: checked.body.answers,
        },
      });
      expect(launched.status).toBe(201);
      const askId = launched.body.id;
      expect(askId).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
      await testInfo.attach('asked', { contentType: 'application/json', body: JSON.stringify({ askId, launchKey }) });

      // Check 3: wait for pending 0 and the ask no longer running, then assert counts.answered == 1.
      let detail: Detail | undefined;
      await expect.poll(async () => {
        const read = await send<Detail>('get', askRoute(runId, askId));
        expect(read.status).toBe(200);
        detail = read.body;
        return detail.pending === 0 && detail.status !== 'running'
          ? 'closed'
          : `${detail.status}/${detail.pending}`;
      }, POLL.EVAL_RESULT).toBe('closed');
      await testInfo.attach('detail', { contentType: 'application/json', body: JSON.stringify(detail) });
      const closed = detail!;
      const row = closed.results[0];
      const diag = `state=${row?.state ?? 'none'} cause=${row?.cause ?? ''} reason=${String(row?.reason ?? '').slice(0, 200)}`;
      expect(closed, diag).toMatchObject({ id: askId, status: 'finished', requested: 1, pending: 0 });
      expect(closed.questions).toEqual([expect.objectContaining({
        key: 'q1',
        name: tpl,
        labels: LABELS,
        kinds: ['scenario'],
        configured_eval: {
          name: tpl, eval_config_id: null, mapping: { [inputKey]: 'scenario' }, applied_settings: null,
        },
      })]);
      const counts: Counts = {
        requested: 1, answered: 1, unmeasured: 0, not_applicable: 0, grading_error: 0,
        infrastructure_error: 0, cancelled: 0, pending: 0, calls_gone: 0,
        rate: { answered: 1, labels: { Yes: 1 } },
      };
      expect(closed.questions[0].counts, diag).toEqual(counts);

      // Check 4: the API detail result row carries answered, Yes, and the minted verdict in reason.
      expect(closed.results).toHaveLength(1);
      expect(closed.results[0], diag).toMatchObject({
        call_execution_id: callId,
        test_execution_id: runId,
        question_key: 'q1',
        state: 'answered',
        cause: '',
        answer: 'Yes',
      });
      expect(closed.results[0].reason ?? '', diag).toContain(verdict);

      // Check 5: storage lane (Postgres simulate_ask and simulate_eval_result).
      expect(await probe.pg<{ id: string; status: string }>(
        'SELECT id::text, status FROM simulate_ask WHERE organization_id = $1 AND launch_key = $2::uuid',
        [actor.organizationId, launchKey],
      )).toEqual([{ id: askId, status: 'finished' }]);
      const stored = await probe.pg<{
        ask_id: string;
        call_execution_id: string;
        question_key: string;
        state: string;
        cause: string;
        label: string | null;
        reason: string | null;
        origin: string;
        template_id: string;
        inputs: unknown;
      }>(
        `SELECT ask_id::text AS ask_id, call_execution_id::text, question_key, state, cause, label,
                reason, origin, question_definition->>'eval_template_id' AS template_id,
                question_definition->'inputs' AS inputs
           FROM simulate_eval_result WHERE call_execution_id = $1`,
        [callId],
      );
      await testInfo.attach('stored', { contentType: 'application/json', body: JSON.stringify(stored) });
      expect(stored).toHaveLength(1);
      expect(stored[0]).toMatchObject({
        ask_id: askId,
        call_execution_id: callId,
        question_key: 'q1',
        origin: 'ask',
        state: 'answered',
        cause: '',
        label: 'Yes',
        template_id: offered,
        inputs: [[inputKey, 'scenario']],
      });
      expect(stored[0].reason ?? '').toContain(verdict);
    } finally {
      // Soft, so a failed removal is reported without hiding a failure above.
      const removed = await actor.api.request('delete', `${API_KEYS}${keyId}/`);
      expect.soft(removed.status, 'remove the synthetic OpenAI key').toBe(200);
    }
  },
);
