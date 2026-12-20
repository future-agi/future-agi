import { randomUUID } from 'node:crypto';
import type { Page } from '@playwright/test';
import { test, expect, signInThroughPage } from '../../lib/page-sign-in';
import { flowAnnotation } from '../../lib/flow-meta';
import { POLL } from '../../lib/state-probe';
import { SkillsFixtures, type FixtureRule } from '../../lib/skills-fixtures';
import { skillDigest, type SkillFile } from '../../lib/skills-consumption';

// frontend/src/routes/paths.js (skills, skills.edit); model_hub/urls_skills_hub{,_v11}.py.
const SKILLS = '/model-hub/skills/';
const UI = '/dashboard/skills';
// One browser action's first-paint budget (README "UI_READY").
const UI_READY = 60_000;
// A repeated answer check is three attempts per version: 12 cases against production is 72
// one-call attempts and the proposal check of 10 cases is 60, run two at a time
// (limits.py max_active_attempts_per_run). Ten ASYNC_JOB budgets each, inside the repeated
// profile's own 1800 s deadline. An assistance job has a 60 s deadline (ASSIST_DEADLINE_SECONDS);
// two budgets let a late job reach its own terminal state.
const RUN_SETTLED = { ...POLL.ASYNC_JOB, timeout: 10 * POLL.ASYNC_JOB.timeout };
const ASSIST_SETTLED = { ...POLL.ASYNC_JOB, timeout: 2 * POLL.ASYNC_JOB.timeout };
// skills_hub/v11/types.py ACTIVE_JOB_STATUSES.
const ACTIVE = ['queued', 'running', 'cancelling'];
// AssistPanel.jsx REVISE_CASE_LIMIT; assist.py MAX_REVISE_CASES.
const REVISE_CASE_LIMIT = 10;
const DOT = '·';
const TIMES = '×';
// assist.py PROMPTS["revise"] opens with this sentence; the fixture tells the revise call by it.
const REVISE_PROMPT = 'Propose a minimal revision of this Agent Skills text bundle';
const DESCRIPTION = 'Use when reporting a synthetic parcel status for the revise-from-failures flow.';
// Each arm's description ends with a sentence of its own. The runner's system message lists the
// description (runner.py build_task_messages), so a fixture rule tells the arms apart by it:
// production v1, the saved draft (also the proposal's base draft) and the proposal.
const PRODUCTION_MARKER = 'Published copy, read the carrier summary.';
const DRAFT_MARKER = 'Read the order record for the status.';
const PROPOSAL_MARKER = 'Report the latest carrier scan, not the order state.';
type ArmName = 'production' | 'draft' | 'proposal';
const ARMS: [ArmName, string][] = [['production', PRODUCTION_MARKER], ['draft', DRAFT_MARKER], ['proposal', PROPOSAL_MARKER]];
const BODY = 'Synthetic policy only. Report the parcel status as JSON with a status field.\n';
const ADDED_LINE = 'Use the latest carrier scan as the status.';
const REASON = 'The failing answers came from the order state; the revision tells the skill to report the latest carrier scan.';
const QUESTION = 'Which carrier scan events should count as the final status?';
// The sixth saved case passes in the source run; the other eleven fail.
const PASSING = 5;

type Envelope<T> = { result: T };
type Draft = { revision: number; base_version: number; files: SkillFile[] };
type Version = { id: string; number: number; digest: string };
type SavedCase = { id: string; title: string; source_group_id: string; prompt: string;
  fixtures: { id: string; name: string; text: string }[]; expected_trigger: null;
  checks: { id: string; kind: 'json_equals'; critical: boolean; config: { pointer: string; value: string } }[]; reviewed: boolean };
type Decision = { state: string; improved_cases: number; regressed_cases: number; unchanged_cases: number; unmatched_cases: number };
type Run = { id: string; status: string; profile: string; validity: string; validity_reasons: string[];
  candidate: { draft_revision: number | null; digest: string }; production: { version_id: string; digest: string } | null;
  base: { draft_revision: number; digest: string } | null; assist_proposal_id: string | null; decision: Decision;
  counts: { planned: number; finished: number; graded: number; errors: number } };
type CaseResult = { case_id: string; variants: { variant: string; attempts: { answer_verdict: string }[] }[] };
type Arm = { planned: number; completed: number; answer_passed: number; answer_graded: number };
type Proposal = { id: string; status: string; kind: string; base_revision: number;
  proposal: { files: SkillFile[]; reason: string; changed_paths: string[] } | null; missing_information: string[];
  exposed_case_ids: string[]; verification: { run_id: string; status: string; validity: string; proposal: Arm; base: Arm;
    decision: Omit<Decision, 'state'>; delta_percentage_points: number | null } | null };
type Failure = { id: string; prompt: string; answer: string;
  observed: { routing_verdict: string; delivery_verdict: string; answer_verdict: string };
  failed_checks: { check_id: string; kind: string; verdict: string }[] };

async function select(page: Page, label: RegExp, option: string) {
  // MUI Select's accessible name includes its currently selected option.
  await page.getByRole('combobox', { name: label }).click();
  await page.getByRole('option', { name: option, exact: true }).click();
}

// TestRunSetup.jsx: the task model and cost stop, then Test → Repeated answer check under More options.
async function chooseRepeatedCheck(page: Page, cost: string) {
  await select(page, /^Task model/, 'gpt-4o-mini');
  await page.getByRole('textbox', { name: 'Maximum estimated cost (USD)', exact: true }).fill(cost);
  await page.getByRole('button', { name: 'More options', exact: true }).click();
  await select(page, /^Test(?:\s|$)/, 'Repeated answer check');
}

test('SKILLS-E2E-155: revise a skill from up to ten failing test cases, check the proposal and save it as the draft', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'SKILLS-E2E-155', area: 'skills',
    userGoal: 'A skill author runs their saved tests, picks up to ten of the failing test cases from that run, has Assist revise the skill from them, checks the proposal against its base draft and saves it as their draft',
    steps: [
      'connect the workspace model and seed, through the API the UI calls, a production skill, the author\'s draft of it and twelve approved test cases',
      'sign in through the sign-in page, open the skill\'s Tests tab and run a repeated answer check of all twelve test cases against production',
      'see the run need changes, with 72 graded attempts, wait until every variant cell shows 3/3 completed, then choose Revise from failures',
      'in the editor\'s Revise from failures panel see only the eleven failing test cases, ten of them chosen and the eleventh disabled under "Choose 1 to 10"',
      'untick one chosen case and tick the eleventh: the unticked case is now the disabled one',
      'choose the workspace model and cost stop, preview the outbound data, authorize it and generate the proposal',
      'review the proposal\'s SKILL.md diff (saved and proposed columns, the removed and added description lines), its open question and its reason',
      'run the proposal check as a repeated answer check against the base draft, read its counts and open its results',
      'save the proposal as the draft, then find the failing run and the proposal check in the Tests tab history',
    ],
    backendChecks: [
      'the source run tested the saved draft against production v1 as a reviewed run: 72 attempts, the draft answer failing on 11 cases and passing on 1, each attempt holding its own arm\'s and case\'s scripted answer (API and PG model_hub_hubskilltestattempt)',
      'the revise preview and create APIs each refuse 11 failing cases and a case that passed in the run, and no proposal row is created',
      'the one outbound assist request in the fixture ledger carries exactly the ten chosen failures with their failed checks and the draft\'s answers, the saved draft files, and no expected answer',
      'the proposal row (PG model_hub_hubskillassistproposal) records kind revise, the source run, the ten chosen case ids and their source groups, and its one assist model call',
      'the proposal check is a diagnostic run of the proposal against its base draft, linked to the proposal, with all ten cases improved and each attempt holding its own arm\'s and case\'s scripted answer (API, PG model_hub_hubskilltestrun and model_hub_hubskilltestattempt)',
      'saving writes the proposal files as the next draft revision with an application receipt naming the author; no version is published and production stays on v1',
      'every model call in PG model_hub_hubskillmodelcall matches the fixture ledger, all 133 answered 200',
    ],
  }),
}, async ({ page, actor, probe }, testInfo) => {
  // Ceiling: 16 UI_READY stages + the sign-in stage (2 UI_READY) + 2 RUN_SETTLED + ASSIST_SETTLED + 60 s setup.
  test.setTimeout(18 * UI_READY + 2 * RUN_SETTLED.timeout + ASSIST_SETTLED.timeout + 60_000);
  let id = '';
  const name = `e2e-revise-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const skillMd = (description: string, body: string) => `---\nname: ${name}\ndescription: ${description}\n---\n${body}`;
  const published: SkillFile[] = [{ path: 'SKILL.md', content: skillMd(`${DESCRIPTION} ${PRODUCTION_MARKER}`, BODY) }];
  const original: SkillFile[] = [{ path: 'SKILL.md', content: skillMd(`${DESCRIPTION} ${DRAFT_MARKER}`, BODY) }];
  // The proposal replaces the draft's sentence with its own and adds one line to the body.
  const revised: SkillFile[] = [{ path: 'SKILL.md', content: skillMd(`${DESCRIPTION} ${PROPOSAL_MARKER}`, `${BODY}${ADDED_LINE}\n`) }];
  const cases: SavedCase[] = Array.from({ length: 12 }, (_, index): SavedCase => {
    const n = String(index + 1).padStart(2, '0');
    return { id: randomUUID(), title: `Parcel ${n}`, source_group_id: randomUUID(),
      prompt: `${name}: What is the status of parcel ${n}? Return JSON with a status field.`,
      fixtures: [{ id: randomUUID(), name: 'Carrier scan', text: `Latest carrier scan for parcel ${n}: handed to the recipient.` }],
      expected_trigger: null,
      checks: [{ id: randomUUID(), kind: 'json_equals', critical: true, config: { pointer: '/status', value: 'delivered' } }],
      reviewed: true };
  });
  const failingIds = cases.filter((_, index) => index !== PASSING).map(row => row.id);
  const caseOf = (caseId: string) => cases.find(row => row.id === caseId)!;
  // Every scripted answer names its arm and case, e.g. {"id":"draft-03","status":"in_transit"} (keys in sorted
  // order); the check reads only /status. Production and the draft fail every case but the sixth; the proposal passes all.
  const answer = (arm: ArmName, caseId: string) => {
    const index = cases.findIndex(row => row.id === caseId);
    return JSON.stringify({ id: `${arm}-${String(index + 1).padStart(2, '0')}`, status: arm === 'proposal' || index === PASSING ? 'delivered' : 'in_transit' });
  };
  const reply = (content: string): NonNullable<FixtureRule['response']> => ({ message: { role: 'assistant', content }, finish_reason: 'stop' });
  const fake = new SkillsFixtures();
  await fake.register([
    // One rule per case and arm: only that arm's description carries its marker.
    ...cases.flatMap(row => ARMS.map(([arm, marker]): FixtureRule =>
      ({ match: { request: row.prompt, turn: 0, system_text: marker }, response: reply(answer(arm, row.id)) }))),
    { match: { request: name, turn: 0, system_text: REVISE_PROMPT },
      response: reply(JSON.stringify({ files: revised, reason: REASON, missing_information: [QUESTION] })) },
  ]);
  const read = async <T>(path: string, params?: Record<string, string | number>) =>
    (await actor.api.get<Envelope<T>>(path, params)).result;
  const settled = async <T extends { status: string }>(path: string, budget: { timeout: number; intervals: number[] }) => {
    // Poll the job's state, so a run that failed is told apart from one that is still running.
    await expect.poll(async () => ACTIVE.includes((await read<T>(path)).status), budget).toBe(false);
    return read<T>(path);
  };
  const runPath = (runId: string) => `${SKILLS}${id}/test-runs/${runId}/`;
  const box = (caseId: string) => page.getByRole('checkbox', { name: `${caseOf(caseId).title} ${DOT} failed`, exact: true });
  try {
    await fake.connect(actor.api);
    // PushRequest, DraftSaveRequest and SaveSuiteRequest: prerequisites only, through the endpoints the UI calls.
    // Production v1 reads its own description; the author's draft of it reads the draft's.
    const seed = (await actor.api.post<Envelope<{ skill: { id: string }; version: Version }>>(`${SKILLS}publish/`, {
      files: published, labels: ['production'], expected_release_revision: 0,
    })).result;
    id = seed.skill.id;
    const draft = (await actor.api.put<Envelope<Draft>>(`${SKILLS}${id}/draft/`, { revision: 0, base_version: 1, files: original })).result;
    const suite = (await actor.api.put<Envelope<{ revision: number; cases: SavedCase[] }>>(`${SKILLS}${id}/tests/`, { revision: 0, cases })).result;
    expect(suite.cases.map(row => [row.id, row.reviewed])).toEqual(cases.map(row => [row.id, true]));
    const me = await actor.api.get<{ id: string | number }>('/accounts/user-info/');
    await testInfo.attach('revise-from-failures-seed', { contentType: 'application/json', body: JSON.stringify({
      id, name, version: seed.version, draftRevision: draft.revision, suiteRevision: suite.revision,
      cases: cases.map(({ id: caseId, title }) => ({ id: caseId, title })), passing: cases[PASSING].id, fixtureHash: fake.fixtureHash }) });

    await test.step('Sign in through the sign-in page', async () => {
      await page.setViewportSize({ width: 1440, height: 900 });
      page.setDefaultTimeout(UI_READY);
      await signInThroughPage(page, actor);
    }, { timeout: 2 * UI_READY });

    await test.step('Open the Tests tab and choose a repeated answer check of every saved test case', async () => {
      await page.goto(`${UI}/${id}?tab=tests`);
      await page.getByRole('tab', { name: 'Run a test', exact: true }).click();
      await expect(page.getByText('12 of 12 test cases selected', { exact: true })).toBeVisible();
      await expect(page.getByText(`Testing your saved draft (revision ${draft.revision}) ${DOT} 12 test cases`, { exact: true })).toBeVisible();
      await expect(page.getByText('Select at most 3 test cases for this test.', { exact: true })).toBeVisible();
      await chooseRepeatedCheck(page, '5');
      await expect(page.getByText('Select at most 3 test cases for this test.', { exact: true })).toHaveCount(0);
    }, { timeout: UI_READY });

    let sourceRunId = '';
    await test.step('Preview the 72-attempt plan, tick the send sentence and run it', async () => {
      await page.getByRole('button', { name: 'Preview repeated answer check', exact: true }).click();
      await page.getByRole('button', { name: 'Technical details', exact: true }).click();
      await expect(page.getByText(`12 test cases ${TIMES} 2 versions ${TIMES} 3 attempts per version = 72 attempts`, { exact: true })).toBeVisible();
      const consent = page.getByRole('checkbox', { name: /^Send (?:this file|these \d+ files) and 12 test cases to .+, up to \$[0-9.]+\. (?:It contains|They contain) no answer keys or grading material\.$/ });
      await consent.check();
      await expect(consent).toBeChecked();
      const response = page.waitForResponse(res => res.url().endsWith(`${SKILLS}${id}/test-runs/`) && res.request().method() === 'POST');
      await page.getByRole('button', { name: 'Run repeated answer check', exact: true }).click();
      const accepted = await response;
      expect(accepted.status(), await accepted.text()).toBe(202);
      const sent = accepted.request().postDataJSON();
      expect(sent).toMatchObject({ acknowledge_provider_processing: true,
        configuration: { candidate: { kind: 'draft', revision: draft.revision, digest: skillDigest(original) },
          cases: { kind: 'saved', suite_revision: suite.revision }, baselines: ['production'], profile: 'repeated', repetitions: 3, purpose: 'regression' },
        inventory_review: { reviewed_all_files: true, no_known_answer_keys: true } });
      expect([...sent.configuration.cases.case_ids].sort()).toEqual(cases.map(row => row.id).sort());
      sourceRunId = (await accepted.json()).result.id;
    }, { timeout: UI_READY });

    const source = await settled<Run>(runPath(sourceRunId), RUN_SETTLED);
    expect([source.status, source.profile, source.validity, source.decision.state]).toEqual(['completed', 'repeated', 'reviewed', 'needs_changes']);
    expect(source.counts).toMatchObject({ planned: 72, finished: 72, graded: 72, errors: 0 });
    expect(source.candidate).toMatchObject({ draft_revision: draft.revision, digest: skillDigest(original) });
    expect(source.production).toMatchObject({ version_id: seed.version.id, digest: seed.version.digest });
    const results = await read<{ count: number; results: CaseResult[] }>(`${runPath(sourceRunId)}results/`, { page_size: 25 });
    expect(results.count).toBe(12);
    expect(Object.fromEntries(results.results.map(row => [row.case_id,
      row.variants.find(variant => variant.variant === 'candidate')!.attempts.map(attempt => attempt.answer_verdict)])))
      .toEqual(Object.fromEntries(cases.map((row, index) => [row.id, Array(3).fill(index === PASSING ? 'pass' : 'fail')])));
    const attempts = await probe.pg<{ case_id: string; variant: string; answer: string; answer_verdict: string; routing_verdict: string }>(
      'SELECT case_id::text AS case_id, variant, answer, answer_verdict, routing_verdict FROM model_hub_hubskilltestattempt WHERE run_id = $1', [sourceRunId]);
    // The candidate is the saved draft: each arm answered each case three times with its own scripted answer.
    const sourceArms: [string, ArmName][] = [['candidate', 'draft'], ['production', 'production']];
    expect(attempts.map(row => [row.case_id, row.variant, row.answer, row.answer_verdict, row.routing_verdict].join('|')).sort())
      .toEqual(cases.flatMap((row, index) => sourceArms.flatMap(([variant, arm]) => Array.from({ length: 3 }, () => [row.id, variant,
        answer(arm, row.id), index === PASSING ? 'pass' : 'fail', 'not_applicable'].join('|')))).sort());
    expect(await probe.pg('SELECT validity, validity_reasons, candidate_digest, assist_proposal_id FROM model_hub_hubskilltestrun WHERE job_id = $1', [sourceRunId]))
      .toEqual([{ validity: 'reviewed', validity_reasons: [], candidate_digest: skillDigest(original), assist_proposal_id: null }]);

    await test.step('See the run need changes in Results', async () => {
      await expect(page.getByRole('heading', { name: 'Needs changes. Review the failed candidate expectations.', exact: true })).toBeVisible();
      await expect(page.getByText(`72 of 72 attempts finished ${DOT} 72 graded ${DOT} 72 answered ${DOT} 0 errors ${DOT} 0 incomplete ${DOT} 0 not started`, { exact: true })).toBeVisible();
      await expect(page.getByText(`0 improved ${DOT} 0 regressed or mixed ${DOT} 12 unchanged ${DOT} 0 unmatched`, { exact: true })).toBeVisible();
      await expect(page.getByRole('row', { name: /^Inspect / })).toHaveCount(12);
    }, { timeout: UI_READY });

    await test.step('Wait until every variant cell shows all three attempts completed', async () => {
      // TestRunResults.jsx VariantCell: 12 test cases × the draft and production columns = 24 cells.
      const comparisons = page.getByRole('table', { name: 'Test case comparisons', exact: true });
      await expect(comparisons.getByText('3/3 completed', { exact: true })).toHaveCount(cases.length * 2, { timeout: UI_READY });
    }, { timeout: UI_READY });

    let preselected: string[] = [];
    await test.step('Choose Revise from failures', async () => {
      await page.getByRole('button', { name: 'Revise from failures', exact: true }).click();
      await page.waitForURL(url => url.pathname === `${UI}/${id}/edit` && url.searchParams.get('assist') === 'revise');
      const params = new URL(page.url()).searchParams;
      expect(params.get('run')).toBe(sourceRunId);
      preselected = (params.get('cases') ?? '').split(',').filter(Boolean);
    }, { timeout: UI_READY });
    // The run hands over at most ten of its failing cases, never the one that passed.
    expect(preselected).toHaveLength(REVISE_CASE_LIMIT);
    expect(new Set(preselected).size).toBe(REVISE_CASE_LIMIT);
    expect(preselected.filter(caseId => failingIds.includes(caseId))).toEqual(preselected);
    const left = failingIds.filter(caseId => !preselected.includes(caseId));
    expect(left).toHaveLength(1);
    const [eleventh] = left;

    await test.step('See only the run\'s failing test cases: ten chosen and the eleventh refused', async () => {
      await expect(page.getByText(`Choose 1 to ${REVISE_CASE_LIMIT}. Only these test cases, their failed checks and the draft's answers are sent.`, { exact: true })).toBeVisible();
      await expect(page.getByRole('checkbox', { name: new RegExp(` ${DOT} failed$`) })).toHaveCount(failingIds.length);
      for (const caseId of failingIds) await expect(box(caseId)).toHaveCount(1);
      await expect(page.getByRole('checkbox', { name: new RegExp(`^${cases[PASSING].title}\\b`) })).toHaveCount(0);
      for (const caseId of preselected) await expect(box(caseId)).toBeChecked();
      await expect(box(eleventh)).not.toBeChecked();
      await expect(box(eleventh)).toBeDisabled();
    }, { timeout: UI_READY });

    // The same refusals on the server, through the preview endpoint the panel calls and the create endpoint (no job, no model call).
    const current = await read<Draft>(`${SKILLS}${id}/draft/`);
    const previewBody = (caseIds: string[]) => ({ kind: 'revise', model: { model_id: 'gpt-4o-mini', temperature: 0, max_output_tokens: 4096 },
      max_estimated_cost_usd: '1', revision: current.revision, expected_digest: skillDigest(current.files), source_run_id: sourceRunId, case_ids: caseIds });
    // The create endpoint takes the same inputs plus its review fields (CreateAssistRequest extends AssistInput)
    // and refuses both selections before it checks the review. A refused selection has no preview to take a
    // fingerprint from, so the review carries a well-formed placeholder.
    const placeholder = '0'.repeat(64);
    const createBody = (caseIds: string[]) => ({ ...previewBody(caseIds), expected_input_fingerprint: placeholder,
      acknowledge_provider_processing: true, outbound_review: { fingerprint: placeholder, false_positive_secret_findings: [] } });
    const refusals: [string, string[], string][] = [
      ['over the cap', [...preselected, eleventh], 'Select at most 10 failing examples.'],
      ['a passing case', [cases[PASSING].id], 'Select examples whose tested draft failed in this run.'],
    ];
    for (const [label, caseIds, message] of refusals) {
      const previewed = await actor.api.request('post', `${SKILLS}${id}/assist/preview/`, { data: previewBody(caseIds) });
      expect([label, 'preview', previewed.status, JSON.stringify(previewed.body).includes(message)]).toEqual([label, 'preview', 400, true]);
      const created = await actor.api.request('post', `${SKILLS}${id}/assist/`, { data: createBody(caseIds), headers: { 'Idempotency-Key': randomUUID() } });
      expect([label, 'create', created.status, JSON.stringify(created.body).includes(message)]).toEqual([label, 'create', 400, true]);
    }
    expect(await probe.pg('SELECT job_id FROM model_hub_hubskillassistproposal WHERE skill_id = $1', [id])).toEqual([]);

    const [dropped] = preselected;
    const chosen = [...preselected.slice(1), eleventh];
    await test.step('Untick one chosen case and tick the eleventh: the cap moves to the unticked case', async () => {
      await box(dropped).uncheck();
      await expect(box(eleventh)).toBeEnabled();
      await box(eleventh).check();
      await expect(box(eleventh)).toBeChecked();
      await expect(box(dropped)).not.toBeChecked();
      await expect(box(dropped)).toBeDisabled();
      // A chosen case shows the request it failed on, read from the run.
      await expect(page.getByText(caseOf(eleventh).prompt, { exact: true })).toBeVisible();
      await expect(page.getByText('These test cases will be marked as used in assistance. A later check on them is diagnostic only.', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });

    await test.step('Choose the workspace model and cost stop, and preview the outbound data', async () => {
      await select(page, /^Workspace model/, 'gpt-4o-mini');
      await page.getByRole('textbox', { name: 'Estimated-cost stop (USD)', exact: true }).fill('1');
      const previewed = page.waitForResponse(res => res.url().endsWith(`${SKILLS}${id}/assist/preview/`) && res.request().method() === 'POST');
      await page.getByRole('button', { name: 'Preview data and spend', exact: true }).click();
      const response = await previewed;
      expect(response.status(), await response.text()).toBe(200);
      const sent = response.request().postDataJSON();
      expect(sent).toMatchObject({ kind: 'revise', source_run_id: sourceRunId, expected_digest: skillDigest(original) });
      expect([...sent.case_ids].sort()).toEqual([...chosen].sort());
      await expect(page.getByText('Confirm outbound processing', { exact: true })).toBeVisible();
      await expect(page.getByRole('textbox', { name: 'Why this is not a real credential' })).toHaveCount(0);
    }, { timeout: UI_READY });

    let proposalId = '';
    let base = 0;
    await test.step('Authorize the provider processing and generate the proposal', async () => {
      await page.getByRole('checkbox', { name: 'I reviewed the outbound data and authorize this provider processing and estimated-cost stop.', exact: true }).check();
      const created = page.waitForResponse(res => res.url().endsWith(`${SKILLS}${id}/assist/`) && res.request().method() === 'POST');
      await page.getByRole('button', { name: 'Generate proposal', exact: true }).click();
      const response = await created;
      expect(response.status(), await response.text()).toBe(202);
      const sent = response.request().postDataJSON();
      expect(sent).toMatchObject({ kind: 'revise', source_run_id: sourceRunId, acknowledge_provider_processing: true });
      expect([...sent.case_ids].sort()).toEqual([...chosen].sort());
      const ack = (await response.json()).result;
      expect(ack).toMatchObject({ kind: 'revise', base_digest: skillDigest(original) });
      proposalId = ack.id;
      base = ack.base_revision;
    }, { timeout: UI_READY });
    const proposalPath = `${SKILLS}${id}/assist/${proposalId}/`;
    const generated = await settled<Proposal>(proposalPath, ASSIST_SETTLED);
    expect(generated).toMatchObject({ status: 'completed', kind: 'revise', base_revision: base, missing_information: [QUESTION], verification: null });
    expect(generated.proposal).toMatchObject({ files: revised, reason: REASON, changed_paths: ['SKILL.md'] });
    expect([...generated.exposed_case_ids].sort()).toEqual([...chosen].sort());

    await test.step('Review the proposal: its SKILL.md diff, open question and reason', async () => {
      await expect(page.getByText('Review the suggestion', { exact: true })).toBeVisible();
      await expect(page.getByText(`Private ${DOT} saved draft r${base}`, { exact: true })).toBeVisible();
      await expect(page.getByText(`Suggested from failing examples, not verified. The ${REVISE_CASE_LIMIT} selected test cases are now marked as used in assistance, so checks on them are diagnostic only.`, { exact: true })).toBeVisible();
      await expect(page.getByText(`SKILL.md ${DOT} modified`, { exact: true })).toBeVisible();
      // AssistProposal.jsx FileDiffs titles the sides; TextDiff.jsx labels each line cell by side, line number and status.
      const changes = page.getByRole('table', { name: 'File changes', exact: true });
      await expect(changes.getByRole('columnheader')).toHaveText(['Saved draft', 'Proposed draft']);
      await expect(changes.getByRole('cell', { name: 'Before line 3, removed', exact: true }).locator('code')).toHaveText(`description: ${DESCRIPTION} ${DRAFT_MARKER}`);
      await expect(changes.getByRole('cell', { name: 'After line 3, added', exact: true }).locator('code')).toHaveText(`description: ${DESCRIPTION} ${PROPOSAL_MARKER}`);
      await expect(changes.getByRole('cell', { name: 'After line 6, added', exact: true }).locator('code')).toHaveText(ADDED_LINE);
      // Nothing else changed: one removed line, two added.
      await expect(changes.getByRole('cell', { name: /, removed$/ })).toHaveCount(1);
      await expect(changes.getByRole('cell', { name: /, added$/ })).toHaveCount(2);
      await expect(page.getByText('Missing facts to resolve', { exact: true })).toBeVisible();
      await expect(page.getByText(QUESTION, { exact: true })).toBeVisible();
      await expect(page.getByText(REASON, { exact: true })).toBeVisible();
    }, { timeout: UI_READY });

    await test.step('Set up the proposal check of the chosen cases against the base draft', async () => {
      await expect(page.getByText('Check this proposal', { exact: true })).toBeVisible();
      await expect(page.getByText(`Checking the AI proposal against base draft r${base} ${DOT} ${REVISE_CASE_LIMIT} test cases`, { exact: true })).toBeVisible();
      await expect(page.getByText(`Choose Repeated answer check under More options to check all ${REVISE_CASE_LIMIT} test cases.`, { exact: true })).toBeVisible();
      await chooseRepeatedCheck(page, '5');
      await expect(page.getByText(`Compared with base draft r${base} only. The result is diagnostic, not independent evidence of improvement.`, { exact: true })).toBeVisible();
    }, { timeout: UI_READY });

    let checkRunId = '';
    await test.step('Preview the proposal check, tick the send sentence and run it', async () => {
      await page.getByRole('button', { name: 'Preview repeated answer check', exact: true }).click();
      // A diagnostic check's send sentence makes no answer-key claim.
      const consent = page.getByRole('checkbox', { name: new RegExp(`^Send (?:this file|these \\d+ files) and ${REVISE_CASE_LIMIT} test cases to .+, up to \\$[0-9.]+\\.$`) });
      await consent.check();
      await expect(consent).toBeChecked();
      const response = page.waitForResponse(res => res.url().endsWith(`${SKILLS}${id}/test-runs/`) && res.request().method() === 'POST');
      await page.getByRole('button', { name: 'Run repeated answer check', exact: true }).click();
      const accepted = await response;
      expect(accepted.status(), await accepted.text()).toBe(202);
      const sent = accepted.request().postDataJSON();
      expect(sent).toMatchObject({
        configuration: { candidate: { kind: 'assist_proposal', proposal_id: proposalId, digest: skillDigest(revised) },
          baselines: ['base'], competitors: [], profile: 'repeated', purpose: 'diagnostic', parent_run_id: null },
        inventory_review: { reviewed_all_files: true, no_known_answer_keys: false } });
      expect([...sent.configuration.cases.case_ids].sort()).toEqual([...chosen].sort());
      checkRunId = (await accepted.json()).result.id;
    }, { timeout: UI_READY });

    const check = await settled<Run>(runPath(checkRunId), RUN_SETTLED);
    expect([check.status, check.validity, check.decision.state, check.assist_proposal_id]).toEqual(['completed', 'diagnostic', 'diagnostic', proposalId]);
    expect(check.validity_reasons).toEqual(['assistance_exposure', 'diagnostic_requested', 'known_answer_keys']);
    expect(check.decision).toMatchObject({ improved_cases: 10, regressed_cases: 0, unchanged_cases: 0, unmatched_cases: 0 });
    expect(check.candidate).toMatchObject({ draft_revision: null, digest: skillDigest(revised) });
    expect(check.base).toMatchObject({ draft_revision: base, digest: skillDigest(original) });
    expect((await read<Proposal>(proposalPath)).verification).toMatchObject({ run_id: checkRunId, status: 'completed', validity: 'diagnostic',
      proposal: { planned: 30, completed: 30, answer_passed: 30, answer_graded: 30 },
      base: { planned: 30, completed: 30, answer_passed: 0, answer_graded: 30 },
      decision: { improved_cases: 10, regressed_cases: 0, unchanged_cases: 0, unmatched_cases: 0 }, delta_percentage_points: null });
    expect(await probe.pg('SELECT assist_proposal_id::text AS proposal_id, validity, validity_reasons, candidate_digest FROM model_hub_hubskilltestrun WHERE job_id = $1', [checkRunId]))
      .toEqual([{ proposal_id: proposalId, validity: 'diagnostic', validity_reasons: ['assistance_exposure', 'diagnostic_requested', 'known_answer_keys'], candidate_digest: skillDigest(revised) }]);
    // The candidate is the proposal and the base is the saved draft: each answered each chosen case three times with its own answer.
    const checkAttempts = await probe.pg<{ case_id: string; variant: string; answer: string; answer_verdict: string }>(
      'SELECT case_id::text AS case_id, variant, answer, answer_verdict FROM model_hub_hubskilltestattempt WHERE run_id = $1', [checkRunId]);
    const checkArms: [string, ArmName, string][] = [['candidate', 'proposal', 'pass'], ['base', 'draft', 'fail']];
    expect(checkAttempts.map(row => [row.case_id, row.variant, row.answer, row.answer_verdict].join('|')).sort())
      .toEqual(chosen.flatMap(caseId => checkArms.flatMap(([variant, arm, verdict]) => Array.from({ length: 3 }, () =>
        [caseId, variant, answer(arm, caseId), verdict].join('|')))).sort());

    await test.step('Read the proposal check: every chosen case improved against the base draft', async () => {
      await expect(page.getByText(`Proposal compared with base draft r${base}`, { exact: true })).toBeVisible();
      await expect(page.getByText(`Proposal: answers passed 30 of 30 graded ${DOT} selection passed 0 of 0 ${DOT} delivery passed 0 of 0 ${DOT} 30 of 30 attempts completed`, { exact: true })).toBeVisible();
      await expect(page.getByText(`Base draft r${base}: answers passed 0 of 30 graded ${DOT} selection passed 0 of 0 ${DOT} delivery passed 0 of 0 ${DOT} 30 of 30 attempts completed`, { exact: true })).toBeVisible();
      await expect(page.getByText(`10 improved ${DOT} 0 regressed or mixed ${DOT} 0 unchanged ${DOT} 0 unmatched`, { exact: true })).toBeVisible();
      await expect(page.getByText('Diagnostic check: the result is not independent evidence of improvement, so no answer delta is reported. Why: these test cases were used to write the proposal; the check ran as a diagnostic; answer keys were not ruled out.', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });

    await test.step('Open the check results: the proposal beside its base draft', async () => {
      await page.getByRole('button', { name: 'Open check results', exact: true }).click();
      await expect(page.getByRole('heading', { name: 'Diagnostic check: these results are not independent improvement evidence.', exact: true })).toBeVisible();
      await expect(page.getByRole('columnheader', { name: 'Proposal', exact: true })).toBeVisible();
      await expect(page.getByRole('columnheader', { name: `Base draft r${base}`, exact: true })).toBeVisible();
      await expect(page.getByRole('row', { name: /^Inspect / })).toHaveCount(REVISE_CASE_LIMIT);
    }, { timeout: UI_READY });

    let applied: Draft | undefined;
    await test.step('Save the proposal as the draft', async () => {
      const response = page.waitForResponse(res => res.url().endsWith(`${proposalPath}apply/`) && res.request().method() === 'POST');
      await page.getByRole('button', { name: 'Save as draft', exact: true }).click();
      const saved = await response;
      expect(saved.status(), await saved.text()).toBe(200);
      expect(saved.request().postDataJSON()).toEqual({ revision: base, expected_digest: skillDigest(original) });
      applied = (await saved.json()).result;
      await expect(page.getByText('Saved as your draft. Nothing was published. Review and test it before publishing.', { exact: true })).toBeVisible();
    }, { timeout: UI_READY });
    expect(applied).toMatchObject({ revision: base + 1, files: revised });
    expect(await read<Draft>(`${SKILLS}${id}/draft/`)).toMatchObject({ revision: base + 1, base_version: 1, files: revised });
    expect(await probe.pg('SELECT revision, files FROM model_hub_hubskilldraft WHERE skill_id = $1 AND discarded_at IS NULL', [id]))
      .toEqual([{ revision: base + 1, files: revised }]);
    const stored = await probe.pg<{ job_id: string; kind: string; base_revision: number; source_run_id: string; selected_case_ids: string[];
      exposed_source_group_ids: string[]; files: SkillFile[]; application_receipt: Record<string, unknown> }>(
      `SELECT job_id::text AS job_id, kind, base_revision::int AS base_revision, source_run_id::text AS source_run_id, selected_case_ids,
        exposed_source_group_ids, proposal->'files' AS files, application_receipt FROM model_hub_hubskillassistproposal WHERE skill_id = $1`, [id]);
    expect(stored.map(row => [row.job_id, row.kind, row.base_revision, row.source_run_id, row.files]))
      .toEqual([[proposalId, 'revise', base, sourceRunId, revised]]);
    expect([...stored[0].selected_case_ids].sort()).toEqual([...chosen].sort());
    expect([...stored[0].exposed_source_group_ids].sort()).toEqual(chosen.map(caseId => caseOf(caseId).source_group_id).sort());
    expect(stored[0].application_receipt).toMatchObject({ revision: base + 1, digest: skillDigest(revised), applied_by: String(me.id), applied_by_api_key: null });
    // Nothing was published: one version, and production still on it.
    expect((await read<{ results: Version[] }>(`${SKILLS}${id}/versions/`)).results.map(row => [row.number, row.digest])).toEqual([[1, seed.version.digest]]);
    expect((await read<{ name: string; version: number }[]>(`${SKILLS}${id}/labels/`)).map(row => [row.name, row.version])).toEqual([['production', 1]]);

    // The outbound assist request: exactly the chosen failures, their failed checks and the draft's answers; no expected answer.
    const ledger = (await fake.ledger()).filter(row => row.kind === 'model');
    expect(ledger.map(row => row.status)).toEqual(Array(72 + 1 + 60).fill(200));
    const assistCalls = ledger.filter(row => row.request === name);
    expect(assistCalls).toHaveLength(1);
    const [assistCall] = assistCalls;
    expect(assistCall.messages![0].content!.startsWith(REVISE_PROMPT)).toBe(true);
    const outbound = assistCall.messages![1].content!;
    expect(outbound.includes('delivered')).toBe(false);
    const payload = JSON.parse(outbound) as { name: string; files: SkillFile[]; failures: Failure[] };
    expect([payload.name, payload.files]).toEqual([name, original]);
    expect(payload.failures.map(row => row.id).sort()).toEqual([...chosen].sort());
    for (const row of payload.failures) {
      expect(row).toMatchObject({ prompt: caseOf(row.id).prompt, answer: answer('draft', row.id),
        observed: { routing_verdict: 'not_applicable', delivery_verdict: 'not_graded', answer_verdict: 'fail' } });
      expect(row.failed_checks.map(item => [item.check_id, item.kind, item.verdict])).toEqual([[caseOf(row.id).checks[0].id, 'json_equals', 'fail']]);
    }
    const calls = await probe.pg<{ job_id: string; kind: string; provider_request_id: string }>(
      'SELECT job_id::text AS job_id, kind, provider_request_id FROM model_hub_hubskillmodelcall WHERE job_id IN ($1, $2, $3)', [sourceRunId, proposalId, checkRunId]);
    expect(calls.map(row => row.provider_request_id).sort()).toEqual(ledger.map(row => `chatcmpl-${row.request_sha256.slice(0, 24)}`).sort());
    expect(calls.filter(row => row.job_id === proposalId).map(row => [row.kind, row.provider_request_id]))
      .toEqual([['assist', `chatcmpl-${assistCall.request_sha256.slice(0, 24)}`]]);
    await testInfo.attach('revise-from-failures-evidence', { contentType: 'application/json', body: JSON.stringify({
      sourceRunId, proposalId, checkRunId, base, preselected, eleventh, dropped, chosen, receipt: stored[0].application_receipt }) });

    await test.step('Find the failing run and the proposal check in the Tests tab history', async () => {
      await page.goto(`${UI}/${id}?tab=tests`);
      const history = page.getByRole('table', { name: 'Test run history' });
      await expect(history.getByRole('cell', { name: `AI proposal on draft r${base}`, exact: true })).toBeVisible();
      await expect(history.getByRole('cell', { name: `Draft r${draft.revision}`, exact: true })).toBeVisible();
      await expect(history.getByRole('row')).toHaveCount(3);
    }, { timeout: UI_READY });
  } finally {
    await fake.dispose();
  }
});
