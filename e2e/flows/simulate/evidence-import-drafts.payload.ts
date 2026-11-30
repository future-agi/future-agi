// Stubbed drafting for SIM-E2E-003 and SIM-E2E-050. Drafting needs the builder and a
// sandbox, which this stack does not start, so the flows serve draft/, review/,
// cases/<id>/ and add/ from the browser. The import itself, the Observe lists and the
// peek stay real. No imports, so the frontend suite can read it too.
//
// TODO(contracts): once the regenerated contracts carry the review, case and add
// shapes, a frontend vitest parses every builder here with the generated zod
// (frontend/src/generated/api-contracts/api.zod.ts), as epochNamesStubs.test.ts does for
// SIM-E2E-041, so a contract change fails the frontend suite instead of leaving these
// stale. Until then the shapes follow frontend/src/api/simulate-environments/evidenceReview.ts.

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
  project_id: projectId,
  dataset_id: null,
  goal: 'reproduce',
  starting_data: 'synthetic',
  suite: '',
  tags: [],
  progress: {
    total: cases.length, pending: 0, queued: 0, drafting: 0, drafted: cases.length,
    blocked: 0, rejected: 0, merged: 0, added: 0, batch_size: 20,
    batches_done: 1, batches_total: 1, stopped: false,
  },
  epoch_blocker: { code: 'e2e_no_epoch', message: 'Epoch is not part of this flow.' },
  epoch_defaults: null,
  epoch: null,
  cases: cases.map(reviewCase),
});

// One draft, as the review's right pane reads it.
export const caseDetail = (one: StubCase): Json => ({
  id: one.id,
  source_id: one.source_id,
  status: 'drafted',
  source_available: true,
  transcript: { status: 'present', reason: '' },
  tool_calls: { status: 'missing', reason: '' },
  tool_inputs: { status: 'missing', reason: '' },
  tool_outputs: { status: 'missing', reason: '' },
  starting_state: { status: 'missing', reason: '' },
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
