import { test } from '../../lib/fixtures';
import { voiceFlow } from './catalog-voice-values.parts';

// Companion of OBS-E2E-008 (catalog-voice-values.spec.ts): no @flow tag or new id;
// keeping the OBS-E2E-008: prefix preserves quarantine matching (lib/quarantine.ts).
test('OBS-E2E-008: status choices stage, native call status filters select only the current project calls',
  ({ page, actor, probe }, testInfo) => voiceFlow('status-choices', { page, actor, probe }, testInfo));
