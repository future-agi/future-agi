import { test } from '../../lib/scope-actors';
import { runUsersParity } from './catalog-user-parity.parts';

// Companion of OBS-E2E-007 (catalog-user-parity.spec.ts): UI stage 4, structured,
// missing, colliding and zero-match selections in project and workspace Users.
test('OBS-E2E-007 companion: Users structured, missing, collision and zero matches in the UI', async ({ browser, scopeActors, scopeProbe }, testInfo) =>
  runUsersParity({ browser, scopeActors, scopeProbe }, testInfo, 'structured'));
