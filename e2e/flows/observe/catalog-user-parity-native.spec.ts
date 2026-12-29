import { test } from '../../lib/scope-actors';
import { runUsersParity } from './catalog-user-parity.parts';

// Companion of OBS-E2E-007 (catalog-user-parity.spec.ts): UI stage 2, the native
// Users identity, type, hash and metric capability.
test('OBS-E2E-007 companion: Users native identity, type, hash and metric filters in the UI', async ({ browser, scopeActors, scopeProbe }, testInfo) =>
  runUsersParity({ browser, scopeActors, scopeProbe }, testInfo, 'native'));
