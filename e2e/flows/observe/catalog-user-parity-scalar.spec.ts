import { test } from '../../lib/scope-actors';
import { runUsersParity } from './catalog-user-parity.parts';

// Companion of OBS-E2E-007 (catalog-user-parity.spec.ts): UI stage 3, scalar
// catalog selections and their exact typed result sets.
test('OBS-E2E-007 companion: Users scalar catalog selections in the UI', async ({ browser, scopeActors, scopeProbe }, testInfo) =>
  runUsersParity({ browser, scopeActors, scopeProbe }, testInfo, 'scalar'));
