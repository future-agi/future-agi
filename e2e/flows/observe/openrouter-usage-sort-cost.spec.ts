import { test } from '../../lib/fixtures';
import { runOpenRouterScenario } from './openrouter-usage.parts';

test.use({ viewport: { width: 1440, height: 900 } });

// Companion of OBS-E2E-052 (openrouter-usage.spec.ts): no @flow tag or new id;
// keeping the OBS-E2E-052: prefix preserves quarantine matching (lib/quarantine.ts).
test('OBS-E2E-052: sort Total Cost stage, ascending and descending order across pages',
  ({ page, actor, probe }, testInfo) => runOpenRouterScenario({ page, actor, probe }, testInfo, 'sort-cost'));
