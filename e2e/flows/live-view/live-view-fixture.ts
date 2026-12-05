import { test as base, expect } from '../../lib/fixtures';
import {
  LiveViewExecutionMode,
  liveViewExecutionMode,
  setOrgLiveViewEnabled,
} from './helpers';

/**
 * Per-test opt-in fixture for Simulation Live View specs (E2E-01..E2E-16).
 *
 * Adds only this worker's organizationId to the E2E SIMULATE_LIVE_VIEW_ORG_IDS
 * allowlist while the spec runs and removes it in teardown so sibling specs
 * (flows/simulate/* and e2e-17-flag-off) remain on the flag-off baseline.
 */
export const test = base.extend<{ liveViewOrgScope: void }>({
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

export { expect };
