import { test } from '../../lib/fixtures';
import { voiceFlow } from './catalog-voice-values.parts';

// Companion of OBS-E2E-008 (catalog-voice-values.spec.ts): no @flow tag or new id;
// keeping the OBS-E2E-008: prefix preserves quarantine matching (lib/quarantine.ts).
test('OBS-E2E-008: scope stage, the sibling project and a fresh primary document keep their own call scope',
  ({ page, actor, probe }, testInfo) => voiceFlow('scope', { page, actor, probe }, testInfo));
