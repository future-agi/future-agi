import { test } from '../../lib/mock-model-fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { runCatalogResultTypes } from './catalog-result-types.parts';

// Requires the separately approved LOCAL background mock and fresh pre-dispatch
// attestation, not merely collection/typecheck. Main owns managed execution and
// secondary-workflow outcome/drain evidence; no skip or softened result matrix.
// Split across two spec files so SCORE graph sweeps and pass/fail + choices +
// invalid proofs run on separate shards.
test.use({ evalBackground: true, viewport: { width: 1600, height: 1100 } });

test('EVAL-E2E-003: typed executed evaluations retain exact native results and reject invalid output', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'EVAL-E2E-003', area: 'evals',
    userGoal: 'Read typed evaluations on real spans, find exactly their matching traces and reject invalid judge output visibly',
    steps: ['ingest distinct mapped inputs for five mock-backed evaluation families',
      'enable multiple choices through Save Version and bind all five evaluations',
      'run a historical task on exactly the two LLM children and inspect their stored results',
      'inspect each span evaluation and select positive, multiple and zero-match native filters',
      'compare both numeric score graphs with the exact matching result identities',
      'execute malformed and semantic-invalid inputs and require visible errors without scored matches'],
    backendChecks: [
      'the task and exact source/config pairs belong to the actor scope and finish successfully',
      'every typed result, explanation and mock usage reaches latest ClickHouse with its exact Postgres identity',
      'native discovery, detail, filtered rows and numeric graph equal the independent outcome matrix',
      'invalid judge output is visibly errored and cannot masquerade as a successful typed result',
    ],
  }),
}, ({ browser, page, actor, probe, mockModel }, testInfo) =>
  runCatalogResultTypes('scores', { browser, page, actor, probe, mockModel }, testInfo));
