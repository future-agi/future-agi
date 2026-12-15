import { test } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { runOpenRouterScenario } from './openrouter-usage.parts';

// Normal desktop viewport: reach horizontally virtualized columns by scrolling,
// not by making the viewport wider than a customer's screen.
test.use({ viewport: { width: 1440, height: 900 } });

// The scenario is split across four spec files so independent stages run on
// separate workers and shards (openrouter-usage-{sort-tokens,sort-cost,details-and-session}.spec.ts).
test('OBS-E2E-052: OpenRouter-shaped traces keep coherent usage through filters, sorting and details', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'OBS-E2E-052', area: 'observe',
    userGoal: 'A developer inspects OpenRouter-shaped traces and trusts content, identities and usage through filtering, sorting and trace/session details',
    steps: [
      'ingest empty-root generation/attempt trees, tiny/zero costs, nested summaries, parent-only and independent-call controls',
      'select Total Tokens greater than 20 in the real Filter panel and cross a real page boundary',
      'scroll to Tokens and Total Cost, sort each ascending and descending, and compare complete UI/API pages with the independent oracle',
      'inspect tiny-cost and usage-control trace details',
      'inspect first-generation session messages and exact Users identities',
    ],
    backendChecks: [
      'A: exact latest source hierarchy, usage, project type and user linkage retain the scoped fixture identities',
      'B: actual filter/sort requests and two complete pages equal the canonical usage oracle with exact total, stable ties and no duplicates',
      'C: trace/span/session API precision and UI displays retain positive subprecision costs, nested 18, equal independent calls and parent-only usage',
      'D: session first-generation messages and Users UI/API identities equal the scoped storage facts',
    ],
  }),
}, ({ page, actor, probe }, testInfo) => runOpenRouterScenario({ page, actor, probe }, testInfo, 'list'));
