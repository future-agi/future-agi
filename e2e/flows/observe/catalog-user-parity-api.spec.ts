import { test } from '../../lib/scope-actors';
import { runUsersParity } from './catalog-user-parity.parts';

// Companion of OBS-E2E-007 (catalog-user-parity.spec.ts): its exact native
// manifest, typed discovery and finite Users filter matrix, with no browser page.
test('OBS-E2E-007 companion: Users native manifest, discovery and filter matrix', async ({ scopeActors, scopeProbe }, testInfo) =>
  runUsersParity({ scopeActors, scopeProbe }, testInfo, 'api'));
