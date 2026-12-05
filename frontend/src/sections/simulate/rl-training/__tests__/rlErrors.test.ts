import { describe, expect, it } from "vitest";

import { RL_ERRORS, rlError } from "../rlErrors";

// Every code in plan v2's "When things go wrong" table (the audit's section 1 errors).
const CODES = [
  "environment_not_chat",
  "policy_agent_not_chat",
  "policy_agent_not_source",
  "environment_not_found",
  "environment_not_stageable",
  "environment_ambiguous",
  "401",
  "rl_trainer_route_refused",
  "environment_mismatch",
  "test_split_refused",
  "unknown_task",
  "invalid_split",
  "session_id_missing",
  "episode_missing",
  "session_not_found",
  "out_of_credits",
  "rl_session_limit",
  "session_starting",
  "sandbox_start_timed_out",
  "sandbox_lost",
  "sandbox_start_unavailable",
  "sandbox_unavailable",
  "scheduler_unavailable",
  "rl_admissions_closed",
  "session_expired",
  "session_cancelled",
  "environment_unlocked",
  "release_removed",
  "session_closed",
  "request_too_large",
  "response_too_large",
  "policy_endpoint_private",
  "policy_invalid",
  "policy_not_called",
  "unknown_tool_format",
  "lock_too_few_test",
  "lock_too_few_train",
  "split_fixed",
  "version_already_locked",
  "version_locked",
];

describe("rlErrors", () => {
  it.each(CODES)("has an entry for %s", (code) => {
    const e = rlError(code);
    expect(e).not.toBeNull();
    expect(e?.title).toBeTruthy();
    expect(e?.body).toBeTruthy();
    expect(e?.retries).toBeTruthy();
    expect(e?.charged).toBeTruthy();
  });

  it("uses the plan's exact words for the refusals a first user meets", () => {
    expect(rlError("out_of_credits")?.title).toBe("You're out of credits");
    expect(rlError("rl_session_limit")?.title).toBe("All 20 practice copies are busy");
    expect(rlError("session_starting")?.body).toBe("This can take up to 15 minutes. Nothing is wrong yet.");
  });

  it("maps each code to one entry", () => {
    const codes = RL_ERRORS.flatMap((e) => e.codes);
    expect(new Set(codes).size).toBe(codes.length);
  });
});
