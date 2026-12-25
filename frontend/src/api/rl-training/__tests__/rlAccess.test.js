import { describe, expect, it } from "vitest";
import { accessFromApi } from "../rlAccess";

describe("accessFromApi", () => {
  it("reads a lock and both kinds of attempt row", () => {
    const access = accessFromApi({
      environment_id: "env-1",
      locked: true,
      rl_available: true,
      reason: null,
      lock: {
        id: "lock-1",
        label: "2026.12.1",
        locked_at: "2026-12-13T09:00:00Z",
        train_tasks: 12,
        test_tasks: 4,
        served_to_trainers: false,
        env_name: null,
        model_env_name: "Airline",
        base_url: "https://x/simulate/api/rl/v1",
        reward_version: "futureagi.reward.v1",
        stale: true,
        changed_at: null,
      },
      trainer_key: {
        id: "key-1",
        name: "RL trainer",
        api_key: "a1b2**********c3d4",
        scope: "environment",
        created_at: "2026-12-12T09:00:00Z",
        expires_at: null,
      },
      sessions: [
        {
          kind: "whole_agent",
          session_id: "s1",
          status: "running",
          scored: false,
        },
        {
          kind: "train_my_model",
          session_id: null,
          run_id: "r1",
          episode_id: "e1",
          status: "complete",
          scored: true,
          reward: 1,
        },
      ],
    });
    expect(access).toMatchObject({
      rlAvailable: true,
      unavailableReason: null,
    });
    expect(access.lock).toMatchObject({
      id: "lock-1",
      lockedAt: "2026-12-13T09:00:00Z",
      trainTasks: 12,
      envName: null,
      servedToTrainers: false,
      stale: true,
      changedAt: null,
    });
    expect(access.trainerKey).toMatchObject({
      maskedApiKey: "a1b2**********c3d4",
      scope: "environment",
    });
    expect(access.sessions[0]).toMatchObject({
      sessionId: "s1",
      runId: null,
      reward: null,
    });
    expect(access.sessions[1]).toMatchObject({
      sessionId: null,
      runId: "r1",
      episodeId: "e1",
      reward: 1,
    });
  });

  it("keeps the reason code apart from the sentence shown for it", () => {
    expect(
      accessFromApi({
        rl_available: false,
        reason: "Voice environments can't run trainer sessions.",
        unavailable_reason: "voice",
      }),
    ).toMatchObject({
      rlAvailable: false,
      unavailableReason: "Voice environments can't run trainer sessions.",
      unavailableCode: "voice",
    });
  });

  it("reads not locked as no lock and no attempts", () => {
    expect(
      accessFromApi({
        environment_id: "env-1",
        locked: false,
        lock: null,
        trainer_key: null,
        sessions: [],
      }),
    ).toEqual({
      environmentId: "env-1",
      locked: false,
      lock: null,
      // An older backend sends no rl_available: null, read as available.
      rlAvailable: null,
      unavailableReason: null,
      unavailableCode: null,
      trainerKey: null,
      sessions: [],
    });
  });
});
