import { test } from '../../lib/fixtures';
import { voiceFlow } from './catalog-voice-values.parts';

// Companion of OBS-E2E-008 (catalog-voice-values.spec.ts): no @flow tag or new id;
// keeping the OBS-E2E-008: prefix preserves quarantine matching (lib/quarantine.ts).
test('OBS-E2E-008: routes edge stage, zero-match and child-only custom suggestions match only the right calls',
  ({ page, actor, probe }, testInfo) => voiceFlow('routes-edge', { page, actor, probe }, testInfo));
