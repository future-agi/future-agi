import { vi } from "vitest";

import { OmegaError } from "src/sections/omega/shared/omegaStates";

import { fakeApi, sandboxView } from "./helpers";

/**
 * The planned Pause shapes in one place. Adjust here when the API settles:
 * - the list answers `capabilities: { pause }`;
 * - each sandbox view carries `actions: { pause }` and, while paused, `pausedAt`
 *   (its `state` stays "active");
 * - POST /workspace/sandboxes/{id}/pause answers the sandbox view.
 */
export const SANDBOX_ID = "sbx_0123456789abcdef01234567";
export const PAUSED_AT = "2026-11-21T10:00:00.000Z";

export const HELPER_LINE =
  "Stops running programs and keeps this sandbox's files. Resume starts it again quickly. After 24 hours paused, it is stopped and saved.";

export const MESSAGES = {
  notCreator: "Only the person who created this sandbox can pause it.",
  gone: "This sandbox no longer exists.",
  unsupported: "Pausing isn't available for this sandbox.",
  rollback: "The sandbox couldn't be paused, and it is still running.",
  quota:
    "You're at your running-sandbox limit. Stop or hibernate another sandbox, then resume this one.",
  conflict: (words) => `This sandbox can't be paused while it is ${words}.`,
};

export const BANNED_WORDS =
  /\b(operator|API key|verified|yet|soon|improved|never|Coming soon)\b/i;

/** An active sandbox the caller may pause. */
export const pausable = (overrides = {}) =>
  sandboxView({ actions: { pause: true }, ...overrides });

/** The same sandbox with pause not offered (non-creator, or capability off). */
export const notPausable = (overrides = {}) =>
  sandboxView({ actions: { pause: false }, ...overrides });

export const paused = (overrides = {}) =>
  sandboxView({
    actions: { pause: false },
    pausedAt: PAUSED_AT,
    hibernatesAt: undefined,
    ...overrides,
  });

/** One failure envelope as the client throws it (status, code, reason). */
export function envelope({ status, code, reason = null, message = "x" }) {
  return new OmegaError({
    state: status >= 500 ? "error" : "refused",
    status,
    code,
    reason,
    message,
  });
}

export const ERRORS = {
  notCreator: () =>
    envelope({ status: 403, code: "role_forbidden", reason: "not_creator" }),
  gone: () => envelope({ status: 404, code: "not_found" }),
  unsupported: () => envelope({ status: 409, code: "pause_unsupported" }),
  rollback: () =>
    envelope({
      status: 502,
      code: "provider_failed",
      reason: "pause_rollback_failed",
    }),
  conflict: () => envelope({ status: 409, code: "conflict" }),
  quota: () => envelope({ status: 409, code: "quota_exceeded" }),
};

/** A fake client whose pause call flips the served sandbox to paused. */
export function pauseApi(initial = pausable(), overrides = {}) {
  let current = initial;
  const api = fakeApi({
    get: vi.fn(async () => current),
    pause: vi.fn(async () => {
      current = paused();
      return current;
    }),
    resume: vi.fn(async () => {
      current = sandboxView();
      return current;
    }),
    ...overrides,
  });
  return api;
}
