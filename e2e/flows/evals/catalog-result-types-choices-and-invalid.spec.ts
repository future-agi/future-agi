import { test } from '../../lib/mock-model-fixtures';
import { runCatalogResultTypes } from './catalog-result-types.parts';

test.use({ evalBackground: true, viewport: { width: 1600, height: 1100 } });

// Companion of EVAL-E2E-003 (catalog-result-types.spec.ts): no @flow tag or new id;
// keeping the EVAL-E2E-003: prefix preserves quarantine matching (lib/quarantine.ts).
test('EVAL-E2E-003: pass/fail, choice, multi-choice filters and invalid judge outputs reject errors visibly',
  ({ browser, page, actor, probe, mockModel }, testInfo) =>
    runCatalogResultTypes('choices-and-invalid', { browser, page, actor, probe, mockModel }, testInfo));
