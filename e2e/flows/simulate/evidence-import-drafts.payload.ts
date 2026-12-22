// Stubbed drafting for SIM-E2E-003 and SIM-E2E-055. Drafting needs the builder and a
// sandbox, which this stack does not start, so the flows serve draft/, review/,
// cases/<id>/ and add/ from the browser. The import itself, the Observe lists and the
// peek stay real. No imports, so the frontend suite can read it too: there
// frontend/src/api/simulate-environments/__tests__/evidenceReview.contract.test.ts parses
// the review and the case with the generated zod, so a contract change fails the
// frontend suite instead of leaving these stale.

type Json = Record<string, unknown>;

export interface StubCase {
  id: string;
  source_id: string;
}

// Each case drafted, titled from its own source so an assertion can anchor on it.
export const titleOf = (sourceId: string) => `Draft of ${sourceId.slice(0, 8)}`;

const reviewCase = (one: StubCase): Json => ({
  id: one.id,
  source_id: one.source_id,
  source_ref: '',
  name: '',
  status: 'drafted',
  reason_code: '',
  reason: '',
  scenario_name: titleOf(one.source_id),
  shows: 'failure',
  variant: 0,
  variant_of: null,
  merged_into: null,
  sources: [{ case_id: one.id, source_id: one.source_id, source_ref: '' }],
});

// The light review read: every case drafted, no batch left, Run Epoch off.
export const draftedReview = (importId: string, projectId: string, cases: StubCase[]): Json => ({
  id: importId,
  source_kind: 'session',
  source_name: null,
  created_at: new Date().toISOString(),
  production: true,
  simulated: false,
  drafting: false,
  reproducing: false,
  reproduce_trials: 0,
  project_id: projectId,
  dataset_id: null,
  goal: 'reproduce',
  starting_data: 'synthetic',
  suite: '',
  tags: [],
  progress: {
    total: cases.length, pending: 0, queued: 0, drafting: 0, drafted: cases.length,
    blocked: 0, rejected: 0, merged: 0, added: 0, batch_size: 20,
    batches_done: 1, batches_total: 1, stopped: false, stopped_reason: null, stopped_message: '',
  },
  epoch_blocker: { code: 'e2e_no_epoch', message: 'Epoch is not part of this flow.' },
  epoch_defaults: {
    surfaces: [{ id: 'prompt', label: 'Instructions', allowed: true, reason: null }],
    locked_paths: [],
    budget_credits: 1500, budget_credits_max: 50000, max_minutes_max: 1440,
    reply_latency_margin_pct: 25, cost_margin_pct: 25,
  },
  epoch: null,
  cases: cases.map(reviewCase),
});

const part = (status: string) => ({ status, reason: '' });

// One draft, as the review's right pane reads it.
export const caseDetail = (one: StubCase): Json => ({
  id: one.id,
  source_id: one.source_id,
  name: '',
  status: 'drafted',
  reason: '',
  simulated: false,
  source_available: true,
  scenario_key: `draft-${one.source_id.slice(0, 8)}`,
  scenario_name: titleOf(one.source_id),
  new_checks: [],
  changed_since_import: null,
  also_from: 0,
  duplicate_of: null,
  trace_ids: [],
  simulated: false,
  started_at: null,
  ended_at: null,
  transcript: { ...part('present'), turns: [] },
  tool_calls: { ...part('missing'), calls: [] },
  tool_inputs: part('missing'),
  tool_outputs: part('missing'),
  starting_state: part('missing'),
  labels: { ...part('missing'), labels: [] },
  expected_outcome: { ...part('missing'), text: '' },
  source_ref: '',
  reason_code: '',
  shows: 'failure',
  draft: {
    name: titleOf(one.source_id),
    instruction: 'Ask where the refund is.',
    tests: 'The agent checks the order before promising a refund.',
    use_case: 'refunds',
    fixture: {},
    sub_goals: [],
    actors: [],
    door_problem: null,
  },
  notes: null,
  evidence_class: 'synthetic',
  redaction_counts: [],
  tools: [],
});


// The add's answer: saved to the suite, nothing else unsaved.
export const addAnswer = (importId: string): Json => ({
  saved: true,
  evidence_import: { id: importId },
});
