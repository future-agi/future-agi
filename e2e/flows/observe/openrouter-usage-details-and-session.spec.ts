import { test } from '../../lib/fixtures';
import { runOpenRouterScenario } from './openrouter-usage.parts';

test.use({ viewport: { width: 1440, height: 900 } });

// Companions of OBS-E2E-052 (openrouter-usage.spec.ts): no @flow tag or new id;
// keeping the OBS-E2E-052: prefix preserves quarantine matching (lib/quarantine.ts).
test('OBS-E2E-052: details stage, tiny-cost and usage-control trace and span precision',
  ({ page, actor, probe }, testInfo) => runOpenRouterScenario({ page, actor, probe }, testInfo, 'details'));

test('OBS-E2E-052: session and Users stage, first-generation messages and exact identities',
  ({ page, actor, probe }, testInfo) => runOpenRouterScenario({ page, actor, probe }, testInfo, 'session'));
