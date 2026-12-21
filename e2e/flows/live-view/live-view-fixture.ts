import { test as base, expect } from '../../lib/fixtures';
import { test as licensedBase } from '../../lib/licensed-customer';
import {
  LiveViewExecutionMode,
  liveViewExecutionMode,
  setOrgLiveViewEnabled,
} from './helpers';

function withLiveViewOrgScope<T extends typeof base>(fixtureBase: T) {
  return fixtureBase.extend<{ liveViewOrgScope: void }>({
    liveViewOrgScope: [
      async ({ actor }, use) => {
        if (liveViewExecutionMode() === LiveViewExecutionMode.STACK) {
          setOrgLiveViewEnabled(actor.organizationId, true);
        }
        try {
          await use();
        } finally {
          if (liveViewExecutionMode() === LiveViewExecutionMode.STACK) {
            setOrgLiveViewEnabled(actor.organizationId, false);
          }
        }
      },
      { auto: true },
    ],
  });
}

/**
 * Per-test opt-in fixture for Simulation Live View specs (E2E-01..E2E-16).
 *
 * Adds only this worker's organizationId to the E2E SIMULATE_LIVE_VIEW_ORG_IDS
 * allowlist while the spec runs and removes it in teardown so sibling specs
 * (flows/simulate/* and e2e-17-flag-off) remain on the flag-off baseline.
 */
export const test = withLiveViewOrgScope(base);

/**
 * Licensed-customer variant for Live View specs that exercise Enterprise-gated
 * Error Feed / Epoch surfaces (e.g. LV-E2E-016) on an unlicensed E2E stack.
 */
export const licensedLiveViewTest = withLiveViewOrgScope(licensedBase);

export { expect };
