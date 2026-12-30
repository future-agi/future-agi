import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { runCatalogScoreLifecycle } from './catalog-score-lifecycle.parts';

test('ANNOT-E2E-003: corrected span annotations change exact filter matches', {
  tag: ['@flow'],
  annotation: flowAnnotation({ id: 'ANNOT-E2E-003', area: 'annotations',
    userGoal: 'Submit and correct typed human span annotations and find only spans with the current score',
    steps: ['ingest two traces and configure six native label controls',
      'submit numeric, star, text, thumbs and single/multiple choices on the selected span',
      'select every annotation in the real Observe filter',
      'correct the same scores in the drawer and compare old/new matches',
      'soft-delete only the synthetic scores through the public endpoint and verify exclusion'],
    backendChecks: ['UI-submitted scores have exact label, span, annotator, queue and tenant identities in Postgres',
      'the scores mirrored in TrajectDB retain every typed value and exact Postgres identity',
      'configured catalog choices and real UI/list filters agree for every annotation type',
      'UI corrections preserve score IDs and append the old typed value to latest PG/TrajectDB history',
      'old and soft-deleted scores cannot match while current corrected scores match only the annotated span'],
  }),
}, ({ browser, page, request, actor, probe }, testInfo) =>
  runCatalogScoreLifecycle('span', { browser, page, apiRequest: request, actor, probe }, testInfo));
