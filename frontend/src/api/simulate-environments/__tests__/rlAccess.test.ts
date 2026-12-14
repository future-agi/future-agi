import { beforeEach, describe, expect, it, vi } from "vitest";

import { openRewardExample } from "src/sections/simulate/environments/workspace/runFromCode/runFromCode";

import { mintRlTrainerKey } from "../rlAccess";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: vi.fn() },
}));

describe("RL trainer key mint", () => {
  beforeEach(() => mocks.post.mockReset());

  it("names the environment with the field the key serializer accepts", async () => {
    mocks.post.mockResolvedValue({
      data: { result: { api_key: "k", secret_key: "s" } },
    });
    await mintRlTrainerKey({ keyName: "rl-trainer", environmentId: "env-1" });
    expect(mocks.post).toHaveBeenCalledWith(
      "/accounts/key/generate_secret_key/",
      {
        key_name: "rl-trainer",
        type: "rl_trainer",
        simulation_environment_id: "env-1",
      },
    );
    const body = mocks.post.mock.calls[0][1];
    expect(body).not.toHaveProperty("environment_id");
  });
});

describe("Open Reward example", () => {
  const code = openRewardExample({
    baseUrl: "https://api.example.com/simulate/api/rl/v1/",
    envName: "orders",
  });

  it("calls only routes the RL front door serves", () => {
    expect(code).toContain(
      'BASE = "https://api.example.com/simulate/api/rl/v1"',
    );
    for (const route of [
      "/create_session",
      "/tasks",
      "/create",
      "/task_tools",
      "/call",
      "/delete",
      "/delete_session",
    ])
      expect(code).toContain(`f"{BASE}${route}"`);
    for (const missing of [
      "/environments/",
      "/sessions/",
      "/finish",
      "tools/call",
    ])
      expect(code).not.toContain(missing);
  });

  it("carries the session and environment headers the front door reads", () => {
    expect(code).toContain('"X-Session-ID": session_id');
    expect(code).toContain('"X-Deployment": ENV_NAME');
    expect(code).toContain('json={"split": "train"}');
  });
});
