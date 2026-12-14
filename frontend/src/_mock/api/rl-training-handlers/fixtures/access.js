import { HOST_API } from "src/config-global";

// Real shape: rl_sessions.rl_access, session_view and rl_runs.attempt_rows on dev.
const REWARD_VERSION = "futureagi.reward.v1";
const BASE_URL = `${HOST_API}/simulate/api/rl/v1`;

// A trainer session's release: Playable.release_record (a built lock) plus lock and reward_version.
const release = (label) => ({
  environment: { name: "Airline Rebooking Assistant", digest: "sha256:4f1c9e" },
  suite: { name: "Airline Rebooking Assistant", digest: "sha256:9b07d2" },
  lock: label,
  reward_version: REWARD_VERSION,
});

const minutesAgo = (minutes) =>
  new Date(Date.now() - minutes * 60_000).toISOString();

const SCORED = new Set(["complete", "step_limit"]);

const session = (index, status, overrides = {}) => ({
  kind: "whole_agent",
  run_id: null,
  episode_id: null,
  session_id: `5b1e0c3a-7d2f-4c8e-9a10-${String(index).padStart(12, "0")}`,
  task: `rebook-${index}`,
  split: "train",
  release: release("2026.12.1"),
  reward_version: REWARD_VERSION,
  status,
  ended: status === "running" ? null : status,
  reward: SCORED.has(status) ? index % 2 : null,
  scored: SCORED.has(status),
  // The environment's futureagi_grading block; its "ended" values are unverified.
  grading:
    status === "running"
      ? null
      : {
          graded: SCORED.has(status),
          ended: status,
          reward_definition: REWARD_VERSION,
        },
  cancel_reason:
    status === "cancelled" ? "The trainer closed the session." : null,
  opened_at: minutesAgo(index * 7),
  finished_at: status === "running" ? null : minutesAgo(index * 7 - 3),
  ended_at: status === "running" ? null : minutesAgo(index * 7 - 3),
  ...overrides,
});

// A "train my model" episode: no session id, no grading block.
const episode = (index) => ({
  kind: "train_my_model",
  session_id: null,
  run_id: "8c2d4e6f-1a3b-4c5d-8e9f-0a1b2c3d4e5f",
  episode_id: `9d3e5f70-2b4c-4d6e-9f01-${String(index).padStart(12, "0")}`,
  task: `refund-${index}`,
  split: "train",
  release: {
    environment: {
      name: "Airline Rebooking Assistant",
      digest: "sha256:4f1c9e",
    },
    lock: "2026.12.1",
    reward_version: REWARD_VERSION,
  },
  reward_version: REWARD_VERSION,
  status: "complete",
  ended: null,
  reward: 1,
  scored: true,
  grading: null,
  cancel_reason: null,
  opened_at: minutesAgo(index * 9),
  finished_at: minutesAgo(index * 9 - 4),
  ended_at: minutesAgo(index * 9 - 4),
});

const LOCK = {
  served_to_trainers: true,
  env_name: "Airline Rebooking Assistant",
  model_env_name: "Airline Rebooking Assistant",
  base_url: BASE_URL,
  reward_version: REWARD_VERSION,
  // rl_sessions.rl_access merges lock_drift in; full seeds a lock the environment moved on from.
  stale: false,
  changed_at: null,
};

const LONG_NAME =
  "Airline rebooking assistant for delayed international connections and partner fares";

const full = {
  lock: { ...LOCK, stale: true, changed_at: minutesAgo(30) },
  sessions: [
    session(1, "running"),
    episode(2),
    session(3, "complete"),
    session(4, "step_limit"),
    session(5, "grading_error"),
    session(6, "cancelled"),
    session(7, "complete"),
  ],
};

// rl_sessions.trainer_key_of: the key that reaches this environment, masked in api_key.
const TRAINER_KEY = {
  id: "3e5a7c90-1b2d-4e6f-8a0c-000000000001",
  name: "RL trainer · workspace",
  api_key: "a1b2**********c3d4",
  scope: "workspace",
  created_at: minutesAgo(2 * 24 * 60),
  expires_at: null,
};

export const accessFixture = {
  full: { ...full, trainer_key: TRAINER_KEY },
  // Not locked comes from the lock state; this is what a lock made in that state reads.
  empty: { lock: LOCK, trainer_key: TRAINER_KEY, sessions: [] },
  // Locked, with no key that reaches the environment yet.
  noKey: { ...full, lock: LOCK, trainer_key: null },
  long: {
    lock: {
      ...LOCK,
      env_name: null,
      model_env_name: LONG_NAME,
      base_url: `${BASE_URL}/${"regional-gateway-".repeat(10)}`.slice(0, 200),
    },
    trainer_key: {
      ...TRAINER_KEY,
      name: `RL trainer · ${LONG_NAME}`,
      api_key: "f00d**********beef",
      scope: "environment",
      created_at: minutesAgo(400 * 24 * 60),
    },
    // 50 rows, the read's cap, every one not scored.
    sessions: Array.from({ length: 50 }, (_, index) =>
      session(index + 1, index % 2 ? "grading_error" : "cancelled", {
        task: `${LONG_NAME.toLowerCase().replaceAll(" ", "-")}-${index + 1}`,
      }),
    ),
  },
};

export const LOCK_SPLIT = {
  full: { train: 12, test: 4 },
  empty: { train: 12, test: 4 },
  long: { train: 10_400, test: 2_600 },
};
